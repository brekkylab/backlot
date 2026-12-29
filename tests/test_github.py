"""GitHub's REST surface: issues, PRs, comments, and the git tree/contents/blobs
codebase serving.

One file per router, so a source's shape assertions live in one place whether they go over HTTP
or call the response builder directly.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import re
import string
import time
from datetime import date
from urllib.parse import parse_qs, quote, urlsplit

import pytest
import yaml
from fastapi import HTTPException

from backlot import store, synth
from backlot.config import Settings
from backlot.pagination import encode_cursor
from backlot.routers.github import _since
from tests._helpers import (
    build_corpus,
    client_for,
    corpus_client,
    crawl_github_repo,
    db_count,
    tiny_corpus,
    tok,
)

# What a trailing slash means on a `/github` path, per route. Measured against api.github.com on
# 2026-09-22 with a token, each request carrying its own cache-buster (the readme rows' README-less
# repository and three slashes on 2026-09-28):
#
#   path                          real
#   ------------------------------|------------------------------------------------------------
#   readme/, readme//             | 200, the repository's own README (the empty directory), or
#                                 | the directory 404 when it holds none
#   readme/{dir}                  | that directory's README, or a 404 naming the directory anchor
#   readme///, readme/{dir}///    | the directory 404: the path may end in at most two slashes
#   contents/{path}/              | 302 to /repositories/{id}/contents/{path}, before resolving
#   git/trees/{ref}/, git/ref/…/  | 404 Not Found — the slash is part of the ref
#   statuses/{sha}/               | 404 Not Found
#   branches/{branch}/            | 404 Branch not found
#   commits/{sha}/                | 422 No commit found for SHA: {sha with the slash}
#
# A trailing slash no route matches at all is `refuse_a_trailing_slash_on_github` in
# `backlot.main`.

_REF_SLASH_ROWS = [
    # suffix, its status and message, and the status of the same suffix without the slash
    ("git/trees/main/", 404, "Not Found", 200),
    ("git/ref/heads/main/", 404, "Not Found", 200),
    ("statuses/main/", 404, "Not Found", 200),
    ("branches/main/", 404, "Branch not found", 200),
    ("commits/main/", 422, "No commit found for SHA: main/", 200),
    # the protection route does not match the slash, so the branch route answers it, as on real;
    # without the slash it is the protection route's own 404
    ("branches/main/protection/", 404, "Branch not found", 404),
    # a ref naming nothing: each route answers its own refusal for the slash, as on real. Without
    # the slash no route matches, and `backlot.main.refuse_a_missing_slash_on_github` answers 404
    ("git/trees/", 404, "Not Found", 404),
    ("git/ref/", 404, "Not Found", 404),
    ("statuses/", 404, "Not Found", 404),
    ("commits/", 422, "No commit found for SHA: ", 404),
]


@pytest.mark.parametrize(
    "suffix, status, message, slash_free", _REF_SLASH_ROWS, ids=[r[0] for r in _REF_SLASH_ROWS]
)
def test_github_a_ref_ending_in_a_slash_is_refused(
    gh_client, gh_org, gh_admin_h, suffix, status, message, slash_free
):
    """Measured: real reads the slash as part of the ref, so each route answers its own refusal for
    a ref naming nothing."""
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/codebase/{suffix}"
    r = c.get(url, headers=gh_admin_h)
    assert r.status_code == status, r.text
    assert r.json()["message"] == message
    # the control: the same URL without the slash
    control = c.get(url.removesuffix("/"), headers=gh_admin_h, follow_redirects=False)
    assert control.status_code == slash_free


_CONTENTS_REDIRECT_ROWS = [
    ("contents/src/", "contents/src"),
    ("contents/src/main.py/", "contents/src/main.py"),
    ("contents/no-such-dir/", "contents/no-such-dir"),
    # measured on python/cpython: what the Location keeps encoded, what it decodes, and that a
    # lower-case escape comes back upper-case (`_CONTENTS_LOCATION_SAFE`)
    ("contents/a%3Fb/", "contents/a%3Fb"),
    ("contents/a%23b/", "contents/a%23b"),
    ("contents/my%20dir/", "contents/my%20dir"),
    ("contents/a%24b%40c/", "contents/a%24b%40c"),
    ("contents/%EB%AC%B8%EC%84%9C/", "contents/%EB%AC%B8%EC%84%9C"),
    ("contents/%eb%ac%b8/", "contents/%EB%AC%B8"),
    ("contents/a%28b%29/", "contents/a(b)"),
    ("contents/a%2Fb/", "contents/a/b"),
]


def test_github_a_contents_path_ending_in_a_slash_redirects(gh_client, gh_org, gh_admin_h):
    """Measured: a 302 to the id-keyed spelling without the slash, before the path resolves to
    anything — a file, a directory and a path that names neither all redirect — with the path
    encoded the way real encodes it."""
    c, _ = gh_client
    rid = synth.github_user_id("codebase")
    answered = {}
    for path, _ in _CONTENTS_REDIRECT_ROWS:
        r = c.get(
            f"/github/repos/{gh_org}/codebase/{path}", headers=gh_admin_h, follow_redirects=False
        )
        answered[path] = (
            # the row is what went on the wire, not a spelling the client normalised first
            r.request.url.raw_path.decode().endswith(f"/codebase/{path}"),
            r.status_code,
            r.headers.get("x-github-media-type"),
            r.headers["location"].split("/github/", 1)[1],
        )
    assert answered == {
        path: (True, 302, None, f"repositories/{rid}/{target}")
        for path, target in _CONTENTS_REDIRECT_ROWS
    }


def test_github_the_contents_redirect_removes_one_slash_and_names_a_content_type(
    gh_client, gh_org, gh_admin_h
):
    """Measured: real removes ONE trailing slash per redirect — `contents/src//` points at
    `contents/src/`, which redirects again — and the 302 carries `text/html;charset=utf-8`, no
    space, and an empty body."""
    c, _ = gh_client
    r = c.get(
        f"/github/repos/{gh_org}/codebase/contents/src//",
        headers=gh_admin_h,
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert r.headers["location"].endswith("/contents/src/")
    assert r.headers["content-type"] == "text/html;charset=utf-8"
    assert r.content == b""
    again = c.get(r.headers["location"], headers=gh_admin_h, follow_redirects=False)
    assert again.status_code == 302 and again.headers["location"].endswith("/contents/src")


def test_github_the_contents_redirect_drops_the_ref_and_is_followable(
    gh_client, gh_org, gh_admin_h
):
    """Measured: `?ref=main` is not carried into the `Location`. Following it answers the listing,
    which is what makes the redirect usable rather than a dead end."""
    c, _ = gh_client
    r = c.get(
        f"/github/repos/{gh_org}/codebase/contents/src/?ref=main",
        headers=gh_admin_h,
        follow_redirects=False,
    )
    assert r.status_code == 302 and "ref=" not in r.headers["location"]
    followed = c.get(r.headers["location"], headers=gh_admin_h)
    assert followed.status_code == 200 and isinstance(followed.json(), list)


def test_github_a_bad_credential_is_answered_before_the_contents_redirect(gh_client, gh_org):
    """Measured: an anonymous caller gets the 302 and a bearer real cannot read gets `Bad
    credentials` first, so the credential is the earlier of the two."""
    c, _ = gh_client
    r = c.get(
        f"/github/repos/{gh_org}/codebase/contents/src/",
        headers={"Authorization": "Bearer nope"},
        follow_redirects=False,
    )
    assert r.status_code == 401 and r.json()["message"] == "Bad credentials"


def test_github_the_id_keyed_spelling_redirects_the_same_way(gh_client, gh_org, gh_admin_h):
    """Measured: `/repositories/{id}/contents/{path}/` answers the same 302 the login-keyed
    spelling does, to the id-keyed path without the slash."""
    c, _ = gh_client
    rid = synth.github_user_id("codebase")
    r = c.get(
        f"/github/repositories/{rid}/contents/src/", headers=gh_admin_h, follow_redirects=False
    )
    assert r.status_code == 302
    assert r.headers["location"].endswith(f"/github/repositories/{rid}/contents/src")


def test_github_a_directory_readme_is_that_directorys_and_acl_scoped(tmp_path):
    """Measured on python/cpython: `readme/Doc` is that directory's README, not the repository's,
    with as many slashes around it as real reads past. The route reads corpus content, so a caller
    the document is not visible to gets the 404 the repository's own lookup gives rather than the
    file. Stated in a corpus of its own, since the bundled ones hold no directory README, none
    spelt `readme.md` or `README`, and none to scope."""
    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "gh-acl-root",
                "repo": "scoped",
                "subtype": "file",
                "path": "README.md",
                "content": "# the repository",
                "author_email": "owner@x.com",
                "visibility": "public",
            },
            {
                # beside `README.md`, as on curl/curl, where `README.md` is the one served
                "source_type": "github",
                "doc_id": "gh-acl-root-plain",
                "repo": "scoped",
                "subtype": "file",
                "path": "README",
                "content": "plain",
                "author_email": "owner@x.com",
                "visibility": "public",
            },
            {
                "source_type": "github",
                "doc_id": "gh-acl-dir",
                "repo": "scoped",
                "subtype": "file",
                "path": "docs/README.md",
                "content": "# the directory",
                "author_email": "owner@x.com",
                "visibility": "private",
            },
            {
                # a second identity for the corpus to mint a token for, so the private file above
                # has someone it is private FROM
                "source_type": "github",
                "doc_id": "gh-acl-outsider",
                "repo": "scoped",
                "title": "unrelated",
                "content": "x",
                "author_email": "outsider@x.com",
                "visibility": "public",
                "number": 1,
            },
            {
                "source_type": "github",
                "doc_id": "gh-lower-readme",
                "repo": "lower",
                "subtype": "file",
                "path": "readme.md",
                "content": "# spelt in lower case",
                "author_email": "owner@x.com",
                "visibility": "public",
            },
            {
                "source_type": "github",
                "doc_id": "gh-plain-readme",
                "repo": "plain",
                "subtype": "file",
                "path": "README",
                "content": "Hello World!\n",
                "author_email": "owner@x.com",
                "visibility": "private",
            },
            {
                # what lets the outsider see the repository, so the README's own scope is what
                # hides it
                "source_type": "github",
                "doc_id": "gh-plain-outsider",
                "repo": "plain",
                "title": "unrelated",
                "content": "x",
                "author_email": "outsider@x.com",
                "visibility": "public",
                "number": 1,
            },
        ],
    )
    with client_for(s, reload=True) as c:
        admin = {"Authorization": f"Bearer {s.admin_token}"}
        org = c.get("/_meta/users", headers=admin).json()["org"]
        tokens = yaml.safe_load(s.tokens_path.read_text(encoding="utf-8"))["users"]
        outsider = next(u["token"] for u in tokens if u["email"] == "outsider@x.com")
        url = f"/github/repos/{org}/scoped/readme/docs"
        got = c.get(url, headers=admin).json()
        assert got["path"] == "docs/README.md"
        assert base64.b64decode(got["content"]).decode() == "# the directory"
        root = c.get(f"/github/repos/{org}/scoped/readme", headers=admin).json()
        assert root["path"] == "README.md"
        # measured on python/cpython `Doc`: two trailing slashes and a doubled leading one still
        # name the directory, a third trailing one does not
        for tail in ("readme/docs/", "readme/docs//", "readme//docs"):
            r = c.get(f"/github/repos/{org}/scoped/{tail}", headers=admin)
            assert r.status_code == 200 and r.json()["path"] == "docs/README.md", tail
        assert c.get(f"/github/repos/{org}/scoped/readme/docs///", headers=admin).status_code == 404
        # measured on sindresorhus/awesome: a README spelt `readme.md` is the empty directory's too
        lower = c.get(f"/github/repos/{org}/lower/readme/", headers=admin)
        assert lower.status_code == 200 and lower.json()["path"] == "readme.md"
        assert c.get(url, headers={"Authorization": f"Bearer {outsider}"}).status_code == 404
        # measured on octocat/Hello-World: a README with no extension, at either spelling and in
        # either media type
        for tail in ("readme", "readme/"):
            plain = f"/github/repos/{org}/plain/{tail}"
            got = c.get(plain, headers=admin).json()
            assert got["path"] == "README" and got["size"] == 13, tail
            raw = c.get(plain, headers={**admin, "Accept": "application/vnd.github.raw"})
            assert raw.content == b"Hello World!\n", tail
            hidden = c.get(plain, headers={"Authorization": f"Bearer {outsider}"})
            assert hidden.status_code == 404, tail


def test_github_the_redirect_does_not_precede_the_repository(tmp_path):
    """Measured: a repository that does not exist, an owner that does not, and a repository the
    caller cannot see each answer 404 rather than the redirect, so the redirect cannot be built
    before the repository resolves. Without this, a caller could tell a repository the corpus holds
    from one it does not by whether the slash redirected, and read its id off the `Location`. The
    admin's 302 on the same path is the control. Stated in a corpus of its own, since the bundled
    ones hold no repository whose every document is private."""
    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "gh-hidden-file",
                "repo": "hidden",
                "subtype": "file",
                "path": "src/a.md",
                "content": "x",
                "author_email": "owner@x.com",
                "visibility": "private",
            },
            {
                # a second identity for the corpus to mint a token for, so the repository above
                # has someone it is private FROM
                "source_type": "github",
                "doc_id": "gh-open-issue",
                "repo": "open",
                "title": "unrelated",
                "content": "x",
                "author_email": "outsider@x.com",
                "visibility": "public",
                "number": 1,
            },
        ],
    )
    with client_for(s, reload=True) as c:
        admin = {"Authorization": f"Bearer {s.admin_token}"}
        org = c.get("/_meta/users", headers=admin).json()["org"]
        tokens = yaml.safe_load(s.tokens_path.read_text(encoding="utf-8"))["users"]
        outsider = next(u["token"] for u in tokens if u["email"] == "outsider@x.com")

        def slash(owner_repo, headers):
            url = f"/github/repos/{owner_repo}/contents/src/"
            return c.get(url, headers=headers, follow_redirects=False)

        assert slash(f"{org}/hidden", admin).status_code == 302
        for owner_repo, headers in (
            (f"{org}/hidden", {"Authorization": f"Bearer {outsider}"}),
            (f"{org}/no-such-repo-xyz", admin),
            ("no-such-owner-xyz/hidden", admin),
        ):
            r = slash(owner_repo, headers)
            assert r.status_code == 404, (owner_repo, r.text)
            assert "location" not in r.headers


@pytest.mark.parametrize("tail", ["readme/", "readme//"])
def test_github_readme_with_an_empty_directory_is_the_repositorys_own(
    gh_client, gh_org, gh_admin_h, tail
):
    """Measured: `readme/` and `readme//` are a 200 carrying the repository's README, where the
    routes around it answer a trailing slash with a refusal."""
    c, _ = gh_client
    root = c.get(f"/github/repos/{gh_org}/codebase/readme", headers=gh_admin_h).json()
    empty = c.get(f"/github/repos/{gh_org}/codebase/{tail}", headers=gh_admin_h)
    assert empty.status_code == 200 and empty.json()["path"] == root["path"]


_README_404_ROWS = [
    # repo, path, message, where documentation_url ends
    ("codebase", "readme/docs", "Not Found", "#get-a-repository-readme-for-a-directory"),
    # a repository holding no README
    ("gateway", "readme/", "Not Found", "#get-a-repository-readme-for-a-directory"),
    # a README the path would find, behind one slash more than real reads past
    ("codebase", "readme///", "Not Found", "#get-a-repository-readme-for-a-directory"),
    # the ref is refused before the slashes are (measured: `readme///?ref=nope`)
    ("codebase", "readme///?ref=nope", "No commit found for the ref nope", "/v3/repos/contents/"),
    # the root route, on a repository holding no README
    ("gateway", "readme", "Not Found", "#get-a-repository-readme"),
]


@pytest.mark.parametrize(
    "repo, tail, message, anchor",
    _README_404_ROWS,
    ids=[f"{r[0]}-{r[1]}" for r in _README_404_ROWS],
)
def test_github_a_readme_route_holding_none_is_its_own_anchors_404(
    gh_client, gh_org, gh_admin_h, repo, tail, message, anchor
):
    """Measured: the directory route's 404 names `#get-a-repository-readme-for-a-directory`, where
    the root route's names `#get-a-repository-readme`, and it is also what `readme/` answers on a
    repository holding no README and what a path ending in three slashes answers. The raw media
    type answers each of them with the same JSON."""
    c, _ = gh_client
    for accept in ({}, {"Accept": "application/vnd.github.raw"}):
        r = c.get(f"/github/repos/{gh_org}/{repo}/{tail}", headers={**gh_admin_h, **accept})
        assert r.status_code == 404, accept
        assert r.json()["message"] == message
        assert r.json()["documentation_url"].endswith(anchor)


def test_github_serves_a_comment_dated_at_the_epoch(tmp_path):
    """A comment id is an INTEGER and `synth.epoch` hashes a string, so a comment
    dated 1970-01-01T00:00:00Z (which stores as 0, and reached that fallback under truthiness)
    took both endpoints down with an AttributeError."""
    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "gh-zero",
                "repo": "gw",
                "title": "Bug",
                "content": "x",
                "author_email": "a@x.com",
                "visibility": "public",
                "number": 7,
                "comments": [
                    {"content": "at the epoch", "author_email": "b@x.com", "created_ts": 0}
                ],
            }
        ],
    )
    with client_for(s, reload=True) as c:
        h = {"Authorization": f"Bearer {s.admin_token}"}
        org = c.get("/_meta/users", headers=h).json()["org"]
        (comment,) = c.get(f"/github/repos/{org}/gw/issues/7/comments", headers=h).json()
        assert comment["created_at"].startswith("1970-01-01T00:00:00")
        assert (
            c.get(f"/github/repos/{org}/gw/issues/comments/{comment['id']}", headers=h).json()["id"]
            == comment["id"]
        )


# Which fields belong to which object, from a key-set diff of api.github.com's issue and pull
# bodies. The members of the issue view that no corpus fills in, `sub_issues_summary`, `type` and
# the rest, are held by `test_github_issue_shape`.
#
# `pull_request` is in the issue set because an issue that IS a pull carries that marker — the
# fixture below is exactly that case. A plain issue has the other seven.
ISSUE_ONLY_FIELDS = frozenset(
    {
        "closed_by",
        "events_url",
        "labels_url",
        "pull_request",
        "reactions",
        "repository_url",
        "state_reason",
        "timeline_url",
    }
)
# the members a pull has and a row of the pulls listing does not
LISTING_OMITS = frozenset(
    {
        "additions",
        "changed_files",
        "comments",
        "commits",
        "deletions",
        "maintainer_can_modify",
        "mergeable",
        "mergeable_state",
        "merged",
        "merged_by",
        "rebaseable",
        "review_comments",
    }
)
PULL_ONLY_FIELDS = frozenset(
    {
        "_links",
        "auto_merge",
        "commits_url",
        "maintainer_can_modify",
        "review_comment_url",
        "review_comments_url",
        "statuses_url",
    }
)


def test_admin_github_crawls_all(client, admin_h, ro_conn, org):
    repos = client.get(
        f"/github/orgs/{org}/repos", headers=admin_h, params={"per_page": 100}
    ).json()
    seen = []
    for r in repos:
        seen += crawl_github_repo(client, admin_h, org, r["name"])
    assert len(seen) == db_count(ro_conn, "github")


def _gh_row(conn, title: str):
    """The github row a fixture record with this title became.

    A github number is assigned against the whole corpus, so it cannot be computed from the
    record's own identifier — which does not survive the import anyway. The row is found by
    something the fixture can still see, as any other client would have to."""
    return conn.execute("SELECT * FROM github_items WHERE title = ?", (title,)).fetchone()


def test_github_body_roundtrip(client, admin_h, ro_conn, org):
    doc = ro_conn.execute("SELECT * FROM github_items LIMIT 1").fetchone()

    num = doc["number"]
    issue = client.get(f"/github/repos/{org}/{doc['repo']}/issues/{num}", headers=admin_h).json()
    assert issue["body"] == doc["content"] and issue["title"] == doc["title"]


def test_github_issues_filtered_by_state(client, admin_h, org):
    # gateway repo: gh-issue-1 is open, gh-pr-1 is a closed PR (both surface via /issues)
    open_body = client.get(
        f"/github/repos/{org}/gateway/issues", headers=admin_h, params={"state": "open"}
    ).json()
    assert [i["title"] for i in open_body] == ["Rate limiter drops bursts under 50ms"]
    closed_body = client.get(
        f"/github/repos/{org}/gateway/issues", headers=admin_h, params={"state": "closed"}
    ).json()
    assert [i["title"] for i in closed_body] == ["Fix token-bucket refill off-by-one"]
    all_body = client.get(
        f"/github/repos/{org}/gateway/issues", headers=admin_h, params={"state": "all"}
    ).json()
    assert {i["title"] for i in all_body} == {
        "Rate limiter drops bursts under 50ms",
        "Fix token-bucket refill off-by-one",
    }
    # default (no state param) behaves like real GitHub: open only
    default_body = client.get(f"/github/repos/{org}/gateway/issues", headers=admin_h).json()
    assert default_body == open_body


def test_github_pulls_filtered_by_state(client, admin_h, org):
    # gateway repo's only PR (gh-pr-1) is closed
    open_body = client.get(
        f"/github/repos/{org}/gateway/pulls", headers=admin_h, params={"state": "open"}
    ).json()
    assert open_body == []
    closed_body = client.get(
        f"/github/repos/{org}/gateway/pulls", headers=admin_h, params={"state": "closed"}
    ).json()
    assert [p["title"] for p in closed_body] == ["Fix token-bucket refill off-by-one"]
    all_body = client.get(
        f"/github/repos/{org}/gateway/pulls", headers=admin_h, params={"state": "all"}
    ).json()
    assert [p["title"] for p in all_body] == ["Fix token-bucket refill off-by-one"]


@pytest.fixture(scope="module")
def gh_labelled(tmp_path_factory):
    """One repository whose issues carry labels spelt in two cases, one of them a pull and one
    private to hana, beside a labelled source file, for the issue listing's filters."""
    rows = [
        ("Bug", ["bug"], "issue", "public"),
        ("Docs", ["documentation"], "issue", "public"),
        ("Fix", ["BUG", "Documentation"], "pull_request", "public"),
        ("Private bug", ["bug"], "issue", "private"),
        ("Source", ["bug"], "file", "public"),
    ]
    records = [
        {
            "source_type": "github",
            "doc_id": f"label-{i}",
            "repo": "triage",
            "title": title,
            "labels": labels,
            "subtype": kind,
            "visibility": visibility,
            "author_email": "hana@acme.com" if visibility == "private" else "bob@acme.com",
            # cleo authors and comments on nothing: the corpus names that login as an assignee only
            "assignees": {
                "Bug": ["bob@acme.com"],
                "Fix": ["bob@acme.com", "cleo@acme.com"],
                "Private bug": ["hana@acme.com", "dana@acme.com"],
            }.get(title, []),
            # logins the pull names only as a requested reviewer and as a reviewer
            **(
                {
                    "requested_reviewers": ["erin@acme.com"],
                    "reviews": [
                        {"author_email": "rita@acme.com", "state": "APPROVED"},
                        # the schema takes a number here, which is no one's login
                        {"author_email": 7, "state": "COMMENTED"},
                        # a review with no author is served as `reviewer`
                        {"state": "COMMENTED"},
                    ],
                }
                if title == "Fix"
                else {}
            ),
            "state": "open",
            "created": "2026-09-01T00:00:00Z",
            "updated": [
                "2026-11-19T00:00:00Z",
                "2026-11-20T00:00:00Z",
                "2026-11-20T01:00:00Z",
                "2026-11-21T00:00:00Z",
                "2026-11-22T00:00:00Z",
            ][i],
            "comments": [
                {"content": body, "created_ts": stamp, "author_email": "bob@acme.com"}
                for body, stamp in (
                    ("Old", "2026-09-29T00:54:10Z"),
                    ("Boundary", "2026-11-20T00:00:00Z"),
                    ("New", "2026-11-21T00:00:00Z"),
                )
            ],
            **({"path": "src/main.py"} if kind == "file" else {}),
            **({"milestone": "v2"} if title in {"Bug", "Fix"} else {}),
        }
        for i, (title, labels, kind, visibility) in enumerate(rows)
    ]
    with corpus_client(tmp_path_factory.mktemp("gh_labelled"), records) as (c, settings):
        tokens = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        org = c.get("/_meta/users").json()["org"]
        yield (
            c,
            f"/github/repos/{org}/triage/issues",
            {"Authorization": f"Bearer {settings.admin_token}"},
            {"Authorization": f"Bearer {tok(tokens, 'bob@acme.com')}"},
        )


_LABELLED = {"Bug", "Docs", "Fix", "Private bug"}
_BUG = {"Bug", "Fix", "Private bug"}


_LABEL_FILTER = {
    "": _LABELLED,
    "labels=": _LABELLED,
    "labels=bug": _BUG,
    "labels=BUG": _BUG,
    "labels=documentation": {"Docs", "Fix"},
    "labels=bug,documentation": {"Fix"},
    "labels=Documentation,Bug": {"Fix"},
    "labels=bug,bug": _BUG,
    "labels=bug,": _BUG,
    "labels=bug,,": _BUG,
    "labels=zzqq-no-such-label": set(),
    "labels=bug,zzqq-no-such-label": set(),
    "labels=%20bug": set(),
    "labels=bug%20": set(),
    "labels=bug,%20documentation": set(),
    "labels=bug,,documentation": set(),
    # the last of a repeated parameter
    "labels=bug&labels=documentation": {"Docs", "Fix"},
    "labels=documentation&labels=bug": _BUG,
    "labels=bug&labels=": _LABELLED,
    # commas alone, or whitespace alone, filter nothing
    "labels=,": _LABELLED,
    "labels=,,": _LABELLED,
    "labels=%20": _LABELLED,
    "labels=%09": _LABELLED,
    "labels=%C2%A0": _LABELLED,
    "labels=%E3%80%80": _LABELLED,
    "labels=%1C": set(),
    "labels=%20,": set(),
}


# The logins that opened the `triage` rows, as `synth.github_login` builds them from the emails:
# hana's the private issue, bob's every other row.
_BOB = synth.github_login("bob@acme.com")
_HANA = synth.github_login("hana@acme.com")
_BY_BOB = {"Bug", "Docs", "Fix"}
_CLEO = synth.github_login("cleo@acme.com")
_ASSIGNED = {"Bug", "Fix", "Private bug"}

#: What api.github.com served `GET /repos/psf/requests/issues?state=all` for each `creator`,
#: transposed to this corpus (the rule and its date are in
#: :func:`backlot.routers.github.list_issues`): the rows that login opened, compared without case;
#: `[]` for a login that opened none; nothing filtered for an empty value; and of a repeated
#: parameter the last one read.
_CREATOR_FILTER = {
    f"creator={_BOB}": _BY_BOB,
    f"creator={_BOB.upper()}": _BY_BOB,
    f"creator={_HANA}": {"Private bug"},
    "creator=zz-no-such-login": set(),
    "creator=": _LABELLED,
    f"creator={_BOB}&creator=zz-no-such-login": set(),
    f"creator=zz-no-such-login&creator={_BOB}": _BY_BOB,
    f"creator={_BOB}&creator=": _LABELLED,
    # beside `labels`, the two filters are both applied
    f"creator={_BOB}&labels=documentation": {"Docs", "Fix"},
}


#: What api.github.com served the same listing for each `assignee`, transposed to this corpus
#: (the rule and its dates are in :func:`backlot.routers.github.list_issues`): the rows a login is
#: among the assignees of, compared without case; `[]` for an account with none, here the org and
#: the pull's requested reviewer and reviewers; the assigned rows for `*` and the others for
#: `none`; nothing filtered without `=`; and of a repeated parameter the last one read.
_ASSIGNEE_FILTER = {
    f"assignee={_BOB}": {"Bug", "Fix"},
    f"assignee={_BOB.upper()}": {"Bug", "Fix"},
    f"assignee={_CLEO}": {"Fix"},
    f"assignee={_HANA}": {"Private bug"},
    "assignee=acme": set(),
    "assignee=erin": set(),
    "assignee=rita": set(),
    "assignee=reviewer": set(),
    # trailing spaces are not part of a login
    f"assignee={_BOB}%20%20": {"Bug", "Fix"},
    f"assignee={_BOB}+": {"Bug", "Fix"},
    "assignee=*": _ASSIGNED,
    "assignee=none": {"Docs"},
    "assignee": _LABELLED,
    "assignee=zz-no-such-login&assignee=*": _ASSIGNED,
    f"assignee={_BOB}&labels=documentation": {"Fix"},
}


# GitHub's measured issue and comment cutoff rules are in :func:`backlot.routers.github._since`.
# Fixed update times distinguish the inclusive cutoff from creation time and pin each route's
# precision: issues use whole seconds, while comments retain the cutoff's fraction. A time with no
# zone is Pacific time, eight hours behind UTC in November and seven in September.
_SINCE_FILTER = {
    "since=2999-01-01T00:00:00Z": set(),
    "since=2999-02-30": set(),
    "since=2026-02-30": _LABELLED,
    "since=2026-02-31T09:00:00%2B09:00": _LABELLED,
    "since=2026-04-31%2000:00:00": _LABELLED,
    "since=2026-11-19T23:59:59Z": {"Docs", "Fix", "Private bug"},
    "since=2026-11-20T00:00:00Z": {"Docs", "Fix", "Private bug"},
    "since=2026-11-19T16:00:00": {"Docs", "Fix", "Private bug"},
    "since=2026-11-19T16:00:01": {"Fix", "Private bug"},
    "since=2026-11-20T00:00:00": {"Private bug"},
    "since=2026-11-20": {"Private bug"},
    "since=2026-11-20%2000:00:00": {"Private bug"},
    "since=2026-11-20T09:00:00%2B09:00": {"Docs", "Fix", "Private bug"},
    "since=2026-11-19T19:00:00-05:00": {"Docs", "Fix", "Private bug"},
    "since=2026-11-20T00:00:00.000001Z": {"Docs", "Fix", "Private bug"},
    "since=2026-11-20T00:00:00.500Z": {"Docs", "Fix", "Private bug"},
    "since=2026-11-20T00:00:00.999999Z": {"Docs", "Fix", "Private bug"},
    # lowercase `z`, second 60 and hour 24
    "since=2026-11-20T00:00:00z": {"Docs", "Fix", "Private bug"},
    "since=2026-11-19T23:59:60Z": {"Docs", "Fix", "Private bug"},
    "since=2026-11-19T24:00:00Z": {"Docs", "Fix", "Private bug"},
    "since=2026-11-19T24:00:00": {"Private bug"},
    "since=2026-11-19T24:00Z": {"Docs", "Fix", "Private bug"},
    "since=2026-11-19T24:00": {"Private bug"},
    "since=2026-11-19%2024:00": {"Private bug"},
    "since=2026-11-19%2024": {"Private bug"},
    "since=2026-11-20T24": {"Private bug"},
    "since=2026-11-20T24Z": {"Private bug"},
    # an hour with no colon after it, and a week date before a time
    "since=2026-11-19T17": {"Docs", "Fix", "Private bug"},
    "since=2026-11-19T1700": {"Docs", "Fix", "Private bug"},
    "since=2026-11-19%2017": {"Fix", "Private bug"},
    "since=2026-11-19%201700": {"Docs", "Fix", "Private bug"},
    "since=2026-11-20T02Z": {"Private bug"},
    "since=2026-11-20T24-0100": {"Private bug"},
    "since=2026-W47-5T00:00:00Z": set(),
    "since=2026-W47-5%2000:00:00Z": set(),
    "since=2026-11-20T00:00:01Z": {"Fix", "Private bug"},
    "since=2026-11-20T01:00:00Z": {"Fix", "Private bug"},
    "since=2026-11-19T16:00:00&labels=bug": {"Fix", "Private bug"},
    f"since=2026-11-19T16:00:00&creator={_BOB}": {"Docs", "Fix"},
}
_SINCE_MESSAGE = "The since parameter needs to be in ISO 8601 format: YYYY-MM-DDTHH:MM:SSZ"


def test_github_the_issue_and_comment_listings_serve_what_their_filters_keep(gh_labelled):
    """The issue listing's measured filters, transposed to this corpus (the rules and their dates
    are in :func:`backlot.routers.github.list_issues` and :func:`backlot.routers.github._since`),
    asked by the admin and by a token that cannot see the private issue, to which hana's login
    serves `[]`. The pull is served like the issues, and the source file never is. Then the answer
    each listing, the issues and an issue's comments, gives a `since` it cannot read, alone and
    beside another refused value, and the issues give an `assignee` that names no account."""
    c, url, admin, scoped = gh_labelled
    callers = {"admin": (admin, set()), "scoped": (scoped, {"Private bug"})}
    filters = _LABEL_FILTER | _CREATOR_FILTER | _ASSIGNEE_FILTER | _SINCE_FILTER
    answered = {}
    for who, (headers, _) in callers.items():
        for query in filters:
            r = c.get(f"{url}?{query}", headers=headers)
            answered[who, query] = (r.status_code, {row["title"] for row in r.json()})
    assert answered == {
        (who, query): (200, titles - hidden)
        for who, (_, hidden) in callers.items()
        for query, titles in filters.items()
    }
    issue = next(row for row in c.get(url, headers=admin).json() if row["title"] == "Bug")
    comments_url = f"{url}/{issue['number']}/comments"
    comments = c.get(comments_url, headers=admin).json()
    missing_repo = f"{url.rsplit('/', 2)[0]}/no-such-repo/issues"

    def refused(status, message, anchor):
        body = {"message": message, "documentation_url": f"https://docs.github.com/{anchor}"}
        return (status, {**body, "status": str(status)})

    issues_anchor = "rest/issues/issues#list-repository-issues"
    comments_anchor = "rest/issues/comments#list-issue-comments"
    on_issues = refused(422, _SINCE_MESSAGE, issues_anchor)
    on_comments = refused(422, _SINCE_MESSAGE, comments_anchor)
    on_empty = refused(422, "Invalid datetime for since", "v3/issues/#list-issues")
    bad_state = (
        422,
        {
            "message": "Validation Failed",
            "errors": [
                {"value": "bogus", "resource": "Issue", "field": "state", "code": "invalid"}
            ],
            "documentation_url": "https://docs.github.com/v3/issues/#list-issues",
            "status": "422",
        },
    )

    def bad_assignee(value):
        error = {"value": value, "resource": "Issue", "field": "assignee", "code": "invalid"}
        return (422, {**bad_state[1], "errors": [error]})

    bad_milestone = (
        422,
        {
            **bad_state[1],
            "errors": [
                {"value": "abc", "resource": "Issue", "field": "milestone", "code": "invalid"}
            ],
        },
    )
    expected = {
        (url, "assignee=zz-no-such-login"): bad_assignee("zz-no-such-login"),
        (url, "assignee="): bad_assignee(""),
        (url, "assignee=None"): bad_assignee("None"),
        (url, "assignee=NONE"): bad_assignee("NONE"),
        (url, f"assignee=%20{_BOB}"): bad_assignee(f" {_BOB}"),
        (url, f"assignee={_BOB}%09"): bad_assignee(f"{_BOB}\t"),
        (url, "assignee=%20"): bad_assignee(" "),
        (url, "assignee=none%20"): bad_assignee("none "),
        (url, "assignee=*%20"): bad_assignee("* "),
        (url, "assignee=none&assignee=zz-no-such-login"): bad_assignee("zz-no-such-login"),
        (url, "assignee=&since=nope"): bad_assignee(""),
        (url, "assignee=&state=bogus"): bad_state,
        (url, "assignee=&milestone=abc"): bad_milestone,
        (missing_repo, "assignee="): refused(404, "Not Found", issues_anchor),
        (url, "since=nope"): on_issues,
        (url, "since=1700000000"): on_issues,
        (url, "since=2026-02-32"): on_issues,
        (url, "since=2026-00-01"): on_issues,
        (url, "since=2026-11-00"): on_issues,
        (url, "since=2026-13-01"): on_issues,
        (url, "since="): on_empty,
        (url, "since=2026-W47-5"): on_issues,
        (url, "since=2026-W4"): on_issues,
        (url, "since=2026-W"): on_issues,
        (url, "since=2026W475"): on_issues,
        (url, "since=2026-W47T03:00:00Z"): on_issues,
        (url, "since=2026W475T03:00:00Z"): on_issues,
        (url, "since=2026-W4T03:00:00Z"): on_issues,
        (url, "since=2026-W47-5T03Z"): on_issues,
        (url, "since=2026-11-20T23:60:00Z"): on_issues,
        (url, "since=2026-11-20T24:30:00Z"): on_issues,
        (url, "since=2026-11-20T24:00:01Z"): on_issues,
        (url, "since=nope&state=bogus"): bad_state,
        (url, "since=&state=bogus"): bad_state,
        (url, "since=nope&sort=bogus"): on_issues,
        (url, "since=&sort=bogus"): on_empty,
        (url, "since=nope&direction=bogus"): on_issues,
        (url, "since=nope&per_page=abc"): on_issues,
        (missing_repo, "since=nope"): refused(404, "Not Found", issues_anchor),
        (missing_repo, "since="): refused(404, "Not Found", issues_anchor),
        (comments_url, "since=nope"): on_comments,
        (comments_url, "since=1700000000"): on_comments,
        (comments_url, "since=2026-02-32"): on_comments,
        (comments_url, "since=2026-00-01"): on_comments,
        (comments_url, "since=2026-W40-2"): on_comments,
        (comments_url, "since=2026-09-29T24:30:00"): on_comments,
        (comments_url, "since=nope&per_page=abc"): on_comments,
        (comments_url, "since="): (200, comments),
        (f"{url}/999999/comments", "since=nope"): refused(404, "Not Found", comments_anchor),
    }
    answered = {}
    for endpoint, query in expected:
        response = c.get(f"{endpoint}?{query}", headers=admin)
        answered[endpoint, query] = (response.status_code, response.json())
    assert answered == expected
    # a login only a hidden row names is no account to a caller who cannot see that row
    hidden_only = c.get(f"{url}?assignee=dana", headers=scoped)
    assert (hidden_only.status_code, hidden_only.json()) == bad_assignee("dana")
    assert [row["title"] for row in c.get(f"{url}?assignee=dana", headers=admin).json()] == [
        "Private bug"
    ]


#: Each `since` form with an hour and no colon after it, beside the plain value real kept the rows
#: of, as the cutoff it becomes (the readings are in :func:`backlot.routers.github._since`).
_HOUR_ALONE = {
    # after `T`
    "2026-11-16T02": "2026-11-16T00:00:00",
    "2026-11-16T02Z": "2026-11-16T00:00:00",
    "2026-11-16T0000Z": "2026-11-16T00:00:00",
    "2026-11-16T0230": "2026-11-16T00:00:00",
    "2026-11-16T0230Z": "2026-11-16T00:00:00",
    "2026-11-16T023000Z": "2026-11-16T00:00:00",
    "2026-11-16T1230": "2026-11-16T00:00:00",
    "2026-11-16T2400": "2026-11-16T00:00:00",
    "2026-11-16T240000Z": "2026-11-16T00:00:00",
    "2026-11-16T02+0900": "2026-11-16T00:00:00",
    "2026-11-16T02+09": "2026-11-16T00:00:00",
    "2026-11-16T02-0900": "2026-11-16T00:00:00",
    "2026-11-16T24-12": "2026-11-16T00:00:00",
    "2026-11-16T24-0100": "2026-11-16T00:00:00",
    "2026-11-16T24Z": "2026-11-16T00:00:00",
    # after a space
    "2026-11-16 02": "2026-11-16T02:00:00",
    "2026-11-16 12": "2026-11-16T12:00:00",
    "2026-11-16 02Z": "2026-11-16T00:00:00",
    "2026-11-16 0230": "2026-11-16T00:00:00",
    "2026-11-16 0230Z": "2026-11-16T00:00:00",
    "2026-11-16 1230": "2026-11-16T00:00:00",
    "2026-11-16 2400": "2026-11-16T00:00:00",
    "2026-11-16 02+0900": "2026-11-16T00:00:00",
    "2026-11-16 02+09": "2026-11-16T00:00:00",
    "2026-11-16 02-0900": "2026-11-16T00:00:00",
    # before an offset with a colon
    "2026-11-16T02+09:00": "2026-11-16T09:00:00",
    "2026-11-16 02+09:00": "2026-11-16T09:00:00",
    "2026-11-16 02-09:00": "2026-11-16T09:00:00",
    "2026-11-16T02-12:00": "2026-11-16T12:00:00",
    "2026-11-16T24-01:00": "2026-11-16T01:00:00",
    "2026-11-16T24+05:30": "2026-11-16T05:30:00",
}


def test_github_since_reads_an_hour_alone_and_an_offset_after_it_as_real_does():
    """Each row on the issue listing, which compares whole seconds, and on comments, which compare
    the fraction too."""
    for value, plain in _HOUR_ALONE.items():
        assert _since(value) == _since(plain), value
        assert _since(value, comments=True) == _since(plain, comments=True), value


#: Week dates before a time, each with the day it was sent on, and the value real kept the rows of
#: on that day.
_WEEK_DATE_BEFORE_TIME = {
    ("2026-W47-5T00:04:23Z", date(2026, 12, 2)): "2026-12-02T00:04:23Z",
    ("2026-W01-1T00:04:23Z", date(2026, 12, 2)): "2026-12-02T00:04:23Z",
    ("2026-W40-2T00:54:10", date(2026, 12, 2)): "2026-12-02T00:54:10",
    ("2026-W47-5T03:00:00Z", date(2026, 12, 3)): "2026-12-03T03:00:00Z",
    ("2026-W47-5 03:00:00Z", date(2026, 12, 3)): "2026-12-03T03:00:00Z",
    ("2026-W47-8T03:00:00Z", date(2026, 12, 3)): "2026-12-03T03:00:00Z",
    ("2026-W47-0T03:00:00Z", date(2026, 12, 3)): "2026-12-03T03:00:00Z",
    ("2026-W53-1T03:00:00Z", date(2026, 12, 3)): "2026-12-03T03:00:00Z",
    ("2026-W54-1T03:00:00Z", date(2026, 12, 3)): "2026-12-03T03:00:00Z",
    ("2026-W00-1T03:00:00Z", date(2026, 12, 3)): "2026-12-03T03:00:00Z",
}


def test_github_since_reads_a_week_date_before_a_time_on_the_day_of_the_request():
    """The week date's own day (`2026-W47-5` is 2026-11-20) is not read, the request's day is, and
    the same value is read on another day when the request is made on another day. A week date
    alone is refused."""
    for (value, today), on_today in _WEEK_DATE_BEFORE_TIME.items():
        assert _since(value, today=today) == _since(on_today), value
        assert _since(value, comments=True, today=today) == _since(on_today, comments=True), value
    assert _since("2026-W47-5T00:04:23Z", today=date(2026, 12, 3)) == _since("2026-12-03T00:04:23Z")
    with pytest.raises(HTTPException) as refused:
        _since("2026-W47-5", today=date(2026, 12, 2))
    assert refused.value.status_code == 422


#: Walks of one-row pages, each query with the titles it serves and the filter parameters its page
#: links carry.
_FILTERED_WALKS = {
    "since=2026-11-19T23:59:59Z": (
        {"Docs", "Fix", "Private bug"},
        ["since=2026-11-19T23%3A59%3A59Z"],
    ),
    "since=2026-11-19T16:00:00&labels=bug": (
        {"Fix", "Private bug"},
        ["since=2026-11-19T16%3A00%3A00", "labels=bug"],
    ),
    "labels=BUG": (_BUG, ["labels=BUG"]),
    "labels=documentation&labels=bug": (_BUG, ["labels=bug"]),
    "labels=,": (_LABELLED, ["labels=%2C"]),
    f"creator={_BOB}": (_BY_BOB, [f"creator={_BOB}"]),
    f"creator={_BOB.upper()}": (_BY_BOB, [f"creator={_BOB.upper()}"]),
    f"creator={_BOB}&labels=documentation": (
        {"Docs", "Fix"},
        [f"creator={_BOB}", "labels=documentation"],
    ),
    f"assignee={_BOB.upper()}": ({"Bug", "Fix"}, [f"assignee={_BOB.upper()}"]),
    "assignee=*": (_ASSIGNED, ["assignee=%2A"]),
}


def test_github_the_issue_and_comment_listings_filter_before_they_page(gh_labelled):
    """The filters run before the page is cut, so a walk of one-row pages serves each match once,
    and every `next` carries once each filter the listing read, its value as it was spelt (see
    :func:`backlot.routers.github.list_issues`): real echoed `creator=YASHMAHAMULKAR` for that login
    sent in upper case. A separate walk rather than rows of the table above, since what it reads is
    the page links. An issue's comments are walked the same way, with `since`, the one filter that
    listing reads."""
    c, url, admin, _ = gh_labelled
    answered = {}
    for query in _FILTERED_WALKS:
        r = c.get(f"{url}?{query}&per_page=1", headers=admin)
        statuses, titles, links = [], [], []
        for _ in range(len(_LABELLED) + 1):  # Bound the probe if a next link loops.
            statuses.append(r.status_code)
            if r.status_code != 200:
                break
            titles.extend(row["title"] for row in r.json())
            nxt = _link_rels(r.headers.get("Link", "")).get("next")
            if nxt is None:
                break
            links.append(
                sorted(
                    param
                    for param in nxt.partition("?")[2].split("&")
                    if param.startswith(("labels=", "creator=", "assignee=", "since="))
                )
            )
            r = c.get(nxt, headers=admin)
        answered[query] = (statuses, sorted(titles), links)
    assert answered == {
        query: ([200] * len(titles), sorted(titles), [sorted(params)] * (len(titles) - 1))
        for query, (titles, params) in _FILTERED_WALKS.items()
    }
    # An `assignee` with no `=` is served, its links carry `assignee=`, and following one is the
    # empty value's 422, as real's own `next` was.
    first = c.get(f"{url}?assignee&per_page=1", headers=admin)
    nxt = _link_rels(first.headers["Link"])["next"]
    followed = c.get(nxt, headers=admin)
    assert (first.status_code, "assignee=" in nxt.partition("?")[2].split("&")) == (200, True)
    assert (followed.status_code, followed.json()["errors"][0]["value"]) == (422, "")
    issue = next(row for row in c.get(url, headers=admin).json() if row["title"] == "Bug")
    comments_url = f"{url}/{issue['number']}/comments"
    cases = {
        "2999-01-01T00:00:00Z": [],
        "2999-02-30": [],
        "2026-02-30": ["Old", "Boundary", "New"],
        "2026-02-31T09:00:00+09:00": ["Old", "Boundary", "New"],
        "2026-04-31 00:00:00": ["Old", "Boundary", "New"],
        "2026-09-28T17:54:10": ["Old", "Boundary", "New"],
        "2026-09-28T17:54:11": ["Boundary", "New"],
        "2026-11-19T23:59:59Z": ["Boundary", "New"],
        "2026-11-20T00:00:00Z": ["Boundary", "New"],
        "2026-11-20T09:00:00+09:00": ["Boundary", "New"],
        "2026-11-20": ["New"],
        "2026-11-20 00:00:00": ["New"],
        "2026-11-20T00:00:00": ["New"],
        "2026-11-20T00:00:00.000001Z": ["New"],
        "2026-11-20T00:00:00.500Z": ["New"],
        "2026-11-20T00:00:00.999999Z": ["New"],
        "2026-11-20T00:00:01Z": ["New"],
        "": ["Old", "Boundary", "New"],
    }
    answered = {}
    for value in cases:
        response = c.get(comments_url, headers=admin, params={"since": value, "per_page": 1})
        pages, bodies, links = [], [], []
        for _ in range(4):  # Bound the probe if a next link loops.
            rows = response.json()
            pages.append((response.status_code, len(rows)))
            if response.status_code != 200:
                break
            bodies.extend(row["body"] for row in rows)
            nxt = _link_rels(response.headers.get("Link", "")).get("next")
            if nxt is None:
                break
            links.append(parse_qs(urlsplit(nxt).query, keep_blank_values=True).get("since"))
            response = c.get(nxt, headers=admin)
        answered[value] = (pages, bodies, links)
    assert answered == {
        value: ([(200, 1)] * len(bodies) or [(200, 0)], bodies, [[value]] * (len(bodies) - 1))
        for value, bodies in cases.items()
    }


def test_github_the_issue_listing_filters_milestones_and_carries_them_into_pages(gh_labelled):
    c, url, admin, _ = gh_labelled
    unfiltered = c.get(url, headers=admin)
    assert unfiltered.status_code == 200
    milestone = next(
        row["milestone"]["number"] for row in unfiltered.json() if row["title"] == "Bug"
    )
    matches_number = {"Bug", "Fix"}
    validation = {
        "message": "Validation Failed",
        "documentation_url": "https://docs.github.com/v3/issues/#list-issues",
        "status": "422",
    }

    def invalid(field, value):
        return {
            **validation,
            "errors": [{"value": value, "resource": "Issue", "field": field, "code": "invalid"}],
        }

    since_error = {
        **validation,
        "message": _SINCE_MESSAGE,
        "documentation_url": "https://docs.github.com/rest/issues/issues#list-repository-issues",
    }
    table = {
        str(milestone): (200, matches_number),
        f"%2B{milestone}": (200, matches_number),
        f"00{milestone}": (200, matches_number),
        f"{milestone}.5": (200, matches_number),
        f"{milestone}abc": (200, matches_number),
        f"{milestone}e0": (200, matches_number),
        f"0d{milestone}": (200, matches_number),
        f"{milestone // 10}_{milestone % 10}": (200, matches_number),
        "none": (200, {"Docs", "Private bug"}),
        "%2A": (200, matches_number),
        f"{milestone}&state=closed": (200, set()),
        f"{milestone}&labels=nonexistent": (200, set()),
        f"{milestone}&since=2026-11-20T00:00:00Z": (200, {"Fix"}),
        f"{milestone}&since=2999-01-01T00:00:00Z": (200, set()),
        f"{milestone}&milestone=none": (200, {"Docs", "Private bug"}),
        f"{milestone}&milestone": (200, {"Bug", "Docs", "Fix", "Private bug"}),
        f"{milestone}&milestone=": (422, invalid("milestone", "")),
        f"{milestone}&milestone=abc": (422, invalid("milestone", "abc")),
        f"-{milestone}": (422, invalid("milestone", f"-{milestone}")),
        "999999999": (422, invalid("milestone", "999999999")),
        "0": (422, invalid("milestone", "0")),
        "not-a-number": (422, invalid("milestone", "not-a-number")),
        "NONE": (422, invalid("milestone", "NONE")),
        "%20none": (422, invalid("milestone", " none")),
        "%2A%20": (422, invalid("milestone", "* ")),
        "": (422, invalid("milestone", "")),
        "abc&state=bogus": (422, invalid("state", "bogus")),
        "abc&since=nope": (422, invalid("milestone", "abc")),
        "999999999&since=nope": (422, invalid("milestone", "999999999")),
        f"{milestone}&since=nope": (422, since_error),
    }
    actual = {}
    for value in table:
        response = c.get(f"{url}?milestone={value}", headers=admin)
        body = response.json()
        actual[value] = (
            response.status_code,
            {row["title"] for row in body} if isinstance(body, list) else body,
        )
    since = "2026-11-18T00:00:00Z"
    first = c.get(url, headers=admin, params={"milestone": "*", "since": since, "per_page": 1})
    next_url = _link_rels(first.headers.get("Link", "")).get("next", "")
    query = parse_qs(urlsplit(next_url).query)
    second = c.get(next_url, headers=admin) if next_url else first
    bare = c.get(f"{url}?milestone&per_page=1", headers=admin)
    bare_next = _link_rels(bare.headers.get("Link", "")).get("next", "")
    bare_query = parse_qs(urlsplit(bare_next).query, keep_blank_values=True)
    bare_followed = c.get(bare_next, headers=admin) if bare_next else bare
    assert (
        actual,
        query.get("milestone"),
        query.get("since"),
        second.status_code,
        {row["title"] for row in first.json() + second.json()},
        bare.status_code,
        bare_query.get("milestone"),
        bare_followed.status_code,
        bare_followed.json(),
    ) == (table, ["*"], [since], 200, matches_number, 200, [""], 422, invalid("milestone", ""))


def test_github_a_label_has_one_id_throughout_its_repository(gh_labelled):
    """A label has one `id` on every issue and pull that carries it, its name in any case, and
    another name another `id`, with real's members but `url` in the order `_label` and
    `_PULL_LABEL_ORDER` record. `bug` is on two issues, one of them private; the pull carries `BUG`
    and `Documentation`, which the issue listing serves for it too."""
    c, url, admin, _ = gh_labelled
    rows = c.get(url, headers=admin, params={"state": "all"}).json()
    fix = next(row["number"] for row in rows if row["title"] == "Fix")
    pull = c.get(f"{url.removesuffix('/issues')}/pulls/{fix}", headers=admin).json()
    issue_labels = [label for row in rows for label in row["labels"]]
    ids = {}
    for label in issue_labels + pull["labels"]:
        ids.setdefault(label["name"].lower(), set()).add(label["id"])
    assert (
        {name: len(found) for name, found in ids.items()},
        len({found for found_ids in ids.values() for found in found_ids}),
        [label["name"] for label in pull["labels"]],
        {tuple(label) for label in issue_labels},
        {tuple(label) for label in pull["labels"]},
        {label.get("node_id") == synth.node_id("Label", label["id"]) for label in issue_labels},
        {
            (label.get("archived_at", "absent"), label.get("archived_by", "absent"))
            for label in issue_labels + pull["labels"]
        },
    ) == (
        {"bug": 1, "documentation": 1},
        2,
        ["BUG", "Documentation"],
        {
            (
                "id",
                "node_id",
                "name",
                "color",
                "default",
                "description",
                "archived_at",
                "archived_by",
            )
        },
        {
            (
                "id",
                "node_id",
                "name",
                "description",
                "color",
                "default",
                "archived_at",
                "archived_by",
            )
        },
        {True},
        {(None, None)},
    )


def test_github_state_is_reals_enum_refused_on_issues_and_absorbed_on_pulls(tmp_path):
    """GitHub's OpenAPI description declares `state` on the issue and the pull listing as
    `{type: string, enum: [open, closed, all], default: open}`, described "Indicates the state of
    the issues to return." on the one and "Either `open`, `closed`, or `all` to filter by state." on
    the other (read 2026-09-09). Backlot's document declared `{type: string, default: open}` with
    no enum and no description, so a generated client or an agent reading the MCP slice had the
    default and nothing on what else the parameter takes.

    Outside the enum the two routes part, measured on api.github.com on 2026-09-09 against
    `psf/requests`. The issue listing refuses: `state=bogus`, `state=OPEN` and `state=` (empty) are
    each a 422, `Validation Failed`, one `errors` entry carrying the value sent with
    `resource: Issue`, `field: state`, `code: invalid`, `documentation_url`
    `https://docs.github.com/v3/issues/#list-issues`, `content-type: application/json; charset=utf-8`;
    the repository comes first, so the same value on `psf/ghost-zz-9876` is the 404 with the route's
    own anchor. The pull listing absorbs: `pulls?state=bogus` and `?state=OPEN` answer the 87 rows
    `state=open` answers, where `closed` and `all` answer other, larger sets. Backlot filtered on the
    value as sent and answered an empty 200 on both routes, which is neither answer. The corpus is
    built here because no repository in the sample holds an open pull beside a closed one, which is
    what tells the open set from an empty one.
    """
    pulls = [
        {
            "source_type": "github",
            "doc_id": f"gh-pr-{state}",
            "repo": "wide",
            "subtype": "pull_request",
            "state": state,
            "title": f"PR {state}",
            "content": "body",
            "author_email": "ava@acme.com",
            "visibility": "public",
            "head": f"feat/{state}",
            "base": "main",
        }
        for state in ("open", "closed")
    ]
    settings = build_corpus(tmp_path, pulls, name="state.jsonl")
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        org = c.get("/_meta/users").json()["org"]
        spec = c.get("/openapi.json").json()
        for route, description in (
            ("issues", "Indicates the state of the issues to return."),
            ("pulls", "Either `open`, `closed`, or `all` to filter by state."),
        ):
            params = spec["paths"][f"/github/repos/{{owner}}/{{repo}}/{route}"]["get"]["parameters"]
            state = next(p for p in params if p["name"] == "state")
            assert state["description"] == description, route
            assert state["schema"]["enum"] == ["open", "closed", "all"], route
            assert state["schema"]["default"] == "open", route
            assert state["schema"]["type"] == "string", route
        base = f"/github/repos/{org}/wide"
        open_rows = c.get(f"{base}/pulls", headers=h, params={"state": "open"}).json()
        assert [r["title"] for r in open_rows] == ["PR open"]
        assert len(c.get(f"{base}/pulls", headers=h, params={"state": "all"}).json()) == 2
        for value in ("bogus", "OPEN", "", "\x0bbogus"):
            issues = c.get(f"{base}/issues", headers=h, params={"state": value})
            assert issues.status_code == 422, value
            assert issues.headers["content-type"] == "application/json; charset=utf-8"
            assert issues.json() == {
                "message": "Validation Failed",
                "errors": [
                    {"value": value, "resource": "Issue", "field": "state", "code": "invalid"}
                ],
                "documentation_url": "https://docs.github.com/v3/issues/#list-issues",
                "status": "422",
            }, value
            if "\x0b" in value:
                # the row holding a control character, whose `\\u` escape real writes upper-case
                assert rb'"value":"\u000Bbogus"' in issues.content, value
                assert rb"\u000b" not in issues.content, value
            absorbed = c.get(f"{base}/pulls", headers=h, params={"state": value})
            assert absorbed.status_code == 200, value
            assert absorbed.json() == open_rows, value
        # the repository is checked first
        ghost = c.get(
            f"/github/repos/{org}/ghost-zz-9876/issues", headers=h, params={"state": "bogus"}
        )
        assert ghost.status_code == 404
        assert ghost.json()["documentation_url"].endswith("issues/issues#list-repository-issues")


# --- github codebase serving: git tree / contents / blobs / branches / readme ---------
#
# These need `github` `file` docs, which the shared SAMPLE corpus (built once, session-scoped,
# in conftest.py) doesn't carry. Rather than touch conftest.py, `gh_client` below builds its own
# small DB — SAMPLE plus a 'codebase' repo of file docs — the same way conftest._build() does.

_GH_FILE_DOCS = [
    {
        "source_type": "github",
        "doc_id": "gh-file-readme",
        "repo": "codebase",
        "subtype": "file",
        "path": "README.md",
        "title": "README.md",
        "content": "# codebase\n\nCore service source, browsable via the tree/contents API.\n",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    {
        "source_type": "github",
        "doc_id": "gh-file-main",
        "repo": "codebase",
        "subtype": "file",
        "path": "src/main.py",
        "title": "main.py",
        "content": "def main():\n    return 1\n",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    {
        "source_type": "github",
        "doc_id": "gh-file-utils",
        "repo": "codebase",
        "subtype": "file",
        "path": "src/pkg/utils.py",
        "title": "utils.py",
        "content": "def helper():\n    return 2\n",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    {
        "source_type": "github",
        "doc_id": "gh-file-secret",
        "repo": "codebase",
        "subtype": "file",
        "path": "config/secret.yaml",
        "title": "secret.yaml",
        "content": "api_key: shh\n",
        "group": "people",
        "visibility": "group",
        "author_email": "hana@acme.com",
        "author_groups": ["people"],
    },
    # a separate repo (not 'codebase') so this doesn't perturb the exact tree/contents sets the
    # 'codebase' tests assert against
    {
        "source_type": "github",
        "doc_id": "gh-file-unicode",
        "repo": "unicode-repo",
        "subtype": "file",
        "path": "docs/unicode.md",
        "title": "unicode.md",
        "content": "héllo wörld 世界\n",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    # Three snapshots of ONE path, in a repo of its own so the exact tree/contents sets asserted
    # for 'codebase' stay untouched. This is what a corpus recording a file's edits produces: a
    # file is addressed by (repo, path), so these are one file's history, not three files. `created`
    # is explicit on each because a synthesized one lands in 2023-2024 and HEAD would be a coin
    # toss; the middle one states no `ref`, which is the shape a corpus that just dates its
    # snapshots produces.
    {
        "source_type": "github",
        "doc_id": "gh-hist-v1",
        "repo": "history-repo",
        "subtype": "file",
        "path": "svc/rate.py",
        "ref": "pr-1",
        "title": "rate.py",
        "content": "LIMIT = 1\n",
        "created": "2026-01-01T00:00:00Z",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    {
        "source_type": "github",
        "doc_id": "gh-hist-v2",
        "repo": "history-repo",
        "subtype": "file",
        "path": "svc/rate.py",
        "title": "rate.py",
        "content": "LIMIT = 2\n",
        "created": "2026-02-01T00:00:00Z",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    {
        "source_type": "github",
        "doc_id": "gh-hist-v3",
        "repo": "history-repo",
        "subtype": "file",
        "path": "svc/rate.py",
        "ref": "pr-3",
        "title": "rate.py",
        "content": "LIMIT = 3\n",
        "created": "2026-03-01T00:00:00Z",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    {
        "source_type": "github",
        "doc_id": "gh-hist-readme-v1",
        "repo": "history-repo",
        "subtype": "file",
        "path": "README.md",
        "ref": "pr-1",
        "title": "README.md",
        "content": "# history-repo\n\nfirst\n",
        "created": "2026-01-01T00:00:00Z",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    {
        "source_type": "github",
        "doc_id": "gh-hist-readme-v2",
        "repo": "history-repo",
        "subtype": "file",
        "path": "README.md",
        "ref": "pr-3",
        "title": "README.md",
        "content": "# history-repo\n\nsecond\n",
        "created": "2026-03-01T00:00:00Z",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    # a second path in the same repo, so the tree has something to be a set OF
    {
        "source_type": "github",
        "doc_id": "gh-hist-other",
        "repo": "history-repo",
        "subtype": "file",
        "path": "svc/other.py",
        "title": "other.py",
        "content": "OTHER = 0\n",
        "created": "2026-01-15T00:00:00Z",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    # a file doc, deliberately chosen (by brute force over the doc_id) so its synthesized
    # `number` collides with gh-issue-1's in the SAME repo ('gateway') -- reproduces the
    # (repo, number) index-shadowing bug: a file's number must never be able to hide a
    # real issue/PR at that number.
    {
        "source_type": "github",
        "doc_id": "gh-file-collide-88814",
        "repo": "gateway",
        "subtype": "file",
        "path": "src/collide.py",
        "title": "collide.py",
        "content": "# unrelated file content\n",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
]


# A repo carrying BOTH file docs and a pull request, which nothing above does: 'codebase' is
# files-only (test_github_file_excluded_from_issues_and_pulls asserts its pulls are empty) and
# 'gateway' has issues/PRs but only the one collision file. A PR's changeset is synthesized from
# the repo's own file set, so the diff endpoints need a repo where both exist.
_GH_DIFF_DOCS = (
    [
        {
            "source_type": "github",
            "doc_id": f"gh-diff-file-{name}",
            "repo": "diffable",
            "subtype": "file",
            "path": path,
            "title": path.rsplit("/", 1)[-1],
            "content": content,
            "group": "engineering",
            "visibility": "public",
            "author_email": "ava@acme.com",
            "author_groups": ["engineering"],
        }
        for name, path, content in [
            ("app", "app.py", "import sys\n\n\ndef run(argv):\n    return 0\n"),
            ("core", "pkg/core.py", "\n".join(f"line_{i} = {i}" for i in range(1, 31)) + "\n"),
            ("readme", "README.md", "# diffable\n\nA repo whose pulls have a changeset.\n"),
            ("conf", "pkg/conf.toml", '[tool]\nname = "diffable"\n'),
            # no trailing newline: a hunk touching the last line needs git's `\ No newline` marker,
            # and putting that marker mid-file is a diff git refuses to apply
            ("nonl", "pkg/no_newline.cfg", "alpha\nbeta\ngamma"),
        ]
    ]
    + [
        # people-only, so a pull can DECLARE a path the caller cannot see
        {
            "source_type": "github",
            "doc_id": "gh-diff-file-secret",
            "repo": "diffable",
            "subtype": "file",
            "path": "secret/keys.txt",
            "title": "keys.txt",
            "content": "rotate-me\nand-me\n",
            "group": "people",
            "visibility": "group",
            "author_email": "hana@acme.com",
            "author_groups": ["people"],
        }
    ]
    + [
        {
            "source_type": "github",
            "doc_id": "gh-diff-pr",
            "repo": "diffable",
            "subtype": "pull_request",
            "title": "Tighten the run() argv handling",
            "content": "Reworks argv parsing and drops the dead branch.",
            "group": "engineering",
            "visibility": "public",
            "author_email": "bob@acme.com",
            "author_groups": ["engineering"],
            "state": "open",
            "head": "fix/argv",
            "base": "main",
        },
        # The same repo's other pull, this one DECLARING its changeset and carrying both kinds of
        # comment. Four paths so a small per_page actually produces a second page — the synthesized
        # changeset caps at three and could never take the paging branch.
        {
            "source_type": "github",
            "doc_id": "gh-diff-pr-declared",
            "repo": "diffable",
            "subtype": "pull_request",
            "title": "Rename line_1 and document the config",
            "content": "Touches the four files it says it touches.",
            "group": "engineering",
            "visibility": "public",
            "author_email": "bob@acme.com",
            "author_groups": ["engineering"],
            "state": "open",
            "head": "chore/rename",
            "base": "main",
            "changed_paths": ["pkg/core.py", "app.py", "pkg/conf.toml", "README.md"],
            "comments": [
                {"content": "conversation, not anchored", "author_email": "ava@acme.com"},
                {
                    "content": "this line should be a constant",
                    "author_email": "ava@acme.com",
                    "path": "pkg/core.py",
                    "line": 4,
                },
                {
                    "content": "file-level note, no line",
                    "author_email": "ava@acme.com",
                    "path": "app.py",
                    "diff_hunk": "@@ -1,2 +1,3 @@\n import sys\n",
                },
            ],
        },
        # review comments anchored to paths that do NOT resolve: one to no file at all, one to a
        # people-only file. Both drop out of the list, so `review_comments` has to drop them too.
        {
            "source_type": "github",
            "doc_id": "gh-diff-pr-unresolvable",
            "repo": "diffable",
            "subtype": "pull_request",
            "title": "Comments anchored off the tree",
            "content": "body",
            "group": "engineering",
            "visibility": "public",
            "author_email": "bob@acme.com",
            "author_groups": ["engineering"],
            "changed_paths": ["app.py"],
            "comments": [
                {
                    "content": "resolvable",
                    "author_email": "ava@acme.com",
                    "path": "app.py",
                    "line": 1,
                },
                {
                    "content": "no such file",
                    "author_email": "ava@acme.com",
                    "path": "gone/x.py",
                    "line": 1,
                },
                {
                    "content": "people only",
                    "author_email": "hana@acme.com",
                    "path": "secret/keys.txt",
                    "line": 1,
                },
            ],
        },
        {
            "source_type": "github",
            "doc_id": "gh-diff-pr-restricted",
            "repo": "diffable",
            "subtype": "pull_request",
            "title": "Rotate the signing keys",
            "content": "Declares a path only the people group can read.",
            "group": "engineering",
            "visibility": "public",
            "author_email": "hana@acme.com",
            "author_groups": ["people"],
            "changed_paths": ["app.py", "secret/keys.txt"],
        },
        # people-only and OPEN, so the branch listing a caller is served depends on which pulls
        # they can see: its head ref is a branch for hana and not one for bob.
        {
            "source_type": "github",
            "doc_id": "gh-diff-pr-people-only",
            "repo": "diffable",
            "subtype": "pull_request",
            "title": "Move the signing keys behind a rotation job",
            "content": "body",
            "group": "people",
            "visibility": "group",
            "author_email": "hana@acme.com",
            "author_groups": ["people"],
            "state": "open",
            "head": "hana/key-rotation",
            "base": "main",
        },
    ]
)


# A repo that STATES its own refs, and a pull whose head lives in a fork. Both are facts about a
# repository rather than about a document in it, which is what `subtype: "repo"` exists to carry.
_GH_REPO_DOCS = [
    {
        "source_type": "github",
        "subtype": "repo",
        "repo": "stated-repo",
        "default_branch": "trunk",
        # One protected and one not, so `?protected=` has all three of real's answers to give.
        "branches": [{"name": "trunk", "protected": True}, {"name": "release/2026-03"}],
        "tags": ["v1.0", "v1.1"],
    },
    {
        "source_type": "github",
        "doc_id": "gh-stated-file",
        "repo": "stated-repo",
        "subtype": "file",
        "path": "main.py",
        "title": "main.py",
        "content": "print('hi')\n",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
    },
    {
        # OPEN, and its head is a name the repo record does not list: a stated listing is the
        # repo's own answer, so this head does not add itself to it.
        "source_type": "github",
        "doc_id": "gh-stated-pr",
        "repo": "stated-repo",
        "subtype": "pull_request",
        "title": "Work on a branch the repo record does not list",
        "content": "body",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
        "state": "open",
        "head": "never-listed",
        "base": "trunk",
    },
    {
        # `head_repo` naming THIS repo, which is what a corpus writing its own org as the owner
        # produces. It is not a fork, so its head is a branch here like any other.
        "source_type": "github",
        "doc_id": "gh-diff-pr-own-head-repo",
        "repo": "diffable",
        "subtype": "pull_request",
        "title": "Spell out the head repo",
        "content": "body",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
        "state": "open",
        "head": "chore/own-head-repo",
        "head_repo": "acme/diffable",
        "base": "main",
    },
    {
        # A pull from a FORK of `diffable`: its head is a branch of someone else's repo, so it is
        # not a branch of this one however open the pull is.
        "source_type": "github",
        "doc_id": "gh-diff-pr-forked",
        "repo": "diffable",
        "subtype": "pull_request",
        "title": "Fix the argv handling, from a fork",
        "content": "body",
        "group": "engineering",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
        "state": "open",
        "head": "fix/from-a-fork",
        "head_repo": "outsider/diffable",
        "base": "main",
    },
]


@pytest.fixture(scope="module")
def gh_client(tmp_path_factory):
    from tests.conftest import SAMPLE

    settings = build_corpus(
        tmp_path_factory.mktemp("gh_sample"),
        SAMPLE + _GH_FILE_DOCS + _GH_DIFF_DOCS + _GH_REPO_DOCS,
    )
    with client_for(settings) as c:
        yield c, settings


@pytest.fixture(scope="module")
def gh_org(gh_client):
    c, _ = gh_client
    return c.get("/_meta/users").json()["org"]


@pytest.fixture(scope="module")
def gh_user_tokens(gh_client):
    _, settings = gh_client
    data = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
    return {"admin": data["admin_token"], **{u["email"]: u["token"] for u in data["users"]}}


@pytest.fixture(scope="module")
def gh_admin_h(gh_user_tokens):
    return {"Authorization": f"Bearer {gh_user_tokens['admin']}"}


@pytest.fixture(autouse=True)
def _fresh_github_rate_limits(gh_client):
    """A window per test, not per module.

    `gh_client` is module-scoped — one `app.state`, shared by every test of this file that runs in
    the same worker process — so with the refusal `rate_limit_refusal` answers, a shared window
    carries one test's requests into the next and trips it on volume no single test drove itself:
    `code_search`'s 10-a-minute cap is the one this file's own tests cross first, well under real's
    cap, purely from running in the same window as their neighbours."""
    from backlot.routers.github import RateLimitWindows

    c, _ = gh_client
    c.app.state.github_rate_limits = RateLimitWindows()


def test_github_tree_recursive(gh_client, gh_admin_h, gh_org):
    c, _ = gh_client
    body = c.get(
        f"/github/repos/{gh_org}/codebase/git/trees/main",
        headers=gh_admin_h,
        params={"recursive": "1"},
    ).json()
    assert body["truncated"] is False
    paths = {e["path"] for e in body["tree"]}
    assert paths == {
        "README.md",
        "src",
        "src/main.py",
        "src/pkg",
        "src/pkg/utils.py",
        "config",
        "config/secret.yaml",
    }
    content = "def main():\n    return 1\n"
    blob = next(e for e in body["tree"] if e["path"] == "src/main.py")
    assert blob["mode"] == "100644" and blob["type"] == "blob"
    assert blob["sha"] == hashlib.sha1(content.encode()).hexdigest()
    assert blob["size"] == len(content)
    tree_dir = next(e for e in body["tree"] if e["path"] == "src/pkg")
    assert tree_dir["mode"] == "040000" and tree_dir["type"] == "tree"
    assert "size" not in tree_dir


#: Each query string and whether api.github.com answered the tree recursively.
_TREE_RECURSES = {
    "": False,
    "?recursive": False,
    "?recursive=0&recursive": False,
    "?%72ecursive": False,
    "?recursive=": True,
    "?recursive=0": True,
    "?recursive=false": True,
    "?recursive=1": True,
    "?recursive=true": True,
    "?recursive=abc": True,
    "?recursive&recursive=0": True,
    "?%72ecursive=0": True,
}


def test_github_tree_recurses_for_any_recursive_value(gh_client, gh_admin_h, gh_org):
    """Each entry was measured on api.github.com. The rule is
    :func:`backlot.routers.github.get_tree`'s and the percent-encoded name
    :func:`backlot.routers.github._written_bare`'s."""
    c, _ = gh_client
    top = {"README.md", "src", "config"}
    deep = {"src/main.py", "src/pkg", "src/pkg/utils.py", "config/secret.yaml"}
    answered = {}
    for query in _TREE_RECURSES:
        r = c.get(f"/github/repos/{gh_org}/codebase/git/trees/main{query}", headers=gh_admin_h)
        answered[query] = (r.status_code, {e["path"] for e in r.json()["tree"]})
    assert answered == {
        query: (200, top | deep if recursive else top)
        for query, recursive in _TREE_RECURSES.items()
    }


@pytest.mark.parametrize(
    "params,expected",
    [({}, {"main.py", "pkg"}), ({"recursive": "1"}, {"main.py", "pkg", "pkg/utils.py"})],
    ids=["shallow", "recursive"],
)
def test_github_a_subtree_sha_resolves_to_that_subtree(
    gh_client, gh_admin_h, gh_org, params, expected
):
    """git/trees takes a TREE sha, not only a commit-ish, and answers that tree's own entries with
    paths relative to it. That is how a client walks a repo one directory at a time: it reads a
    subtree's sha out of the parent listing and asks for it — which is what fsspec's
    GithubFileSystem does.

    Answering the root for every ref does not fail loudly; it reports the root's entries under the
    child's name, so `ls("src")` yields `src/src` and `src/config` and a recursive walk descends
    until it runs out of stack.
    """
    c, _ = gh_client
    root = c.get(f"/github/repos/{gh_org}/codebase/git/trees/main", headers=gh_admin_h).json()
    src_sha = next(e["sha"] for e in root["tree"] if e["path"] == "src")

    body = c.get(
        f"/github/repos/{gh_org}/codebase/git/trees/{src_sha}", headers=gh_admin_h, params=params
    ).json()

    assert body["sha"] == src_sha, "the response names the tree that was asked for, not the root"
    assert {e["path"] for e in body["tree"]} == expected


def test_github_tree_names_the_commit_or_the_tree_its_ref_resolves_to(
    gh_client, gh_admin_h, gh_org
):
    c, _ = gh_client
    repo = f"/github/repos/{gh_org}/codebase"
    commit = c.get(f"{repo}/commits/main", headers=gh_admin_h).json()
    sha, tree = commit["sha"], commit["commit"]["tree"]["sha"]
    root = c.get(f"{repo}/git/trees/{tree}", headers=gh_admin_h).json()
    src = next(e["sha"] for e in root["tree"] if e["path"] == "src")
    rows = {
        "main": sha,
        "refs/heads/main": sha,
        sha: sha,
        sha[:6]: sha,
        sha.upper(): sha,
        tree: tree,
        tree[:6]: tree,
        tree[:7].upper(): tree,
        src[:5]: src,
        src.upper(): src,
    }
    got = {}
    for ref in rows:
        body = c.get(f"{repo}/git/trees/{ref}", headers=gh_admin_h).json()
        got[ref] = (body.get("sha"), body.get("url"))
    assert got == {ref: (s, f"http://testserver{repo}/git/trees/{s}") for ref, s in rows.items()}
    too_short = c.get(f"{repo}/git/trees/{tree[:4]}", headers=gh_admin_h)
    assert too_short.status_code == 404, (
        "a tree prefix under 5 characters is refused, as a commit's is"
    )


def test_github_contents_directories(gh_client, gh_admin_h, gh_org):
    """Object media wraps the ordinary entries and describes their directory (see
    `_contents_response`); default JSON and raw media retain the array.
    """
    c, _ = gh_client
    repo = f"/github/repos/{gh_org}/codebase"
    tree = c.get(repo + "/git/trees/main", headers=gh_admin_h, params={"recursive": 1}).json()
    shas = {entry["path"]: entry["sha"] for entry in tree["tree"]}
    branch = c.get(f"/github/repos/{gh_org}/codebase/branches/main", headers=gh_admin_h).json()
    shas[""] = branch["commit"]["commit"]["tree"]["sha"]
    paths = {"src": {"main.py", "pkg"}, "src/pkg": {"utils.py"}, "": {"README.md", "src", "config"}}
    media = {
        "application/vnd.github+json": False,
        "application/vnd.github.raw": False,
        "application/vnd.github.object": True,
        "application/vnd.github.object+json": True,
        "application/vnd.github.object;q=0": True,
        "application/vnd.github.raw, application/vnd.github.object": True,
        "application/vnd.github.object, application/vnd.github.raw": True,
        "*/*;q=1, application/vnd.github.object;q=0.5": False,
    }
    answered, expected = {}, {}
    for path, names in paths.items():
        endpoint = repo + "/contents" + ("/" + path if path else "")
        entries = c.get(endpoint, headers=gh_admin_h).json()
        assert {entry["name"] for entry in entries} == names
        url = f"http://testserver{repo}/contents/{path}?ref=main"
        html = f"https://github.com/{gh_org}/codebase/tree/main/{path}"
        git = f"http://testserver{repo}/git/trees/{shas[path]}"
        directory = {
            "name": path.rsplit("/", 1)[-1],
            "path": path,
            "sha": shas[path],
            "size": 0,
            "url": url,
            "html_url": html,
            "git_url": git,
            "download_url": None,
            "type": "dir",
            "_links": {"self": url, "git": git, "html": html},
            "entries": entries,
        }
        for accept, wrapped in media.items():
            response = c.get(endpoint, headers={**gh_admin_h, "Accept": accept})
            answered[path, accept] = (response.status_code, response.json())
            expected[path, accept] = (200, directory if wrapped else entries)
    assert answered == expected
    slashed = c.get(
        f"/github/repos/{gh_org}/diffable/contents",
        headers={**gh_admin_h, "Accept": "application/vnd.github.object"},
        params={"ref": "chore/rename"},
    ).json()
    url = f"http://testserver/github/repos/{gh_org}/diffable/contents/?ref=chore/rename"
    html = f"https://github.com/{gh_org}/diffable/tree/chore/rename/"
    links = (
        slashed["url"],
        slashed["html_url"],
        slashed["_links"]["self"],
        slashed["_links"]["html"],
    )
    assert links == (url, html, url, html)


def test_github_contents_file(gh_client, gh_admin_h, gh_org):
    c, _ = gh_client
    body = c.get(f"/github/repos/{gh_org}/codebase/contents/src/main.py", headers=gh_admin_h).json()
    content = "def main():\n    return 1\n"
    assert body["type"] == "file" and body["encoding"] == "base64"
    assert base64.b64decode(body["content"]).decode() == content
    assert body["sha"] == hashlib.sha1(content.encode()).hexdigest()
    assert body["name"] == "main.py" and body["path"] == "src/main.py"

    answered = {
        accept: c.get(
            f"/github/repos/{gh_org}/codebase/contents/src/main.py",
            headers={**gh_admin_h, "Accept": accept},
        ).json()
        for accept in ("application/vnd.github.object", "application/vnd.github.object+json")
    }
    assert answered == {accept: body for accept in answered}


def test_github_blob_by_sha(gh_client, gh_admin_h, gh_org):
    c, _ = gh_client
    content = "def main():\n    return 1\n"
    sha = hashlib.sha1(content.encode()).hexdigest()
    body = c.get(f"/github/repos/{gh_org}/codebase/git/blobs/{sha}", headers=gh_admin_h).json()
    assert body["sha"] == sha and body["encoding"] == "base64"
    assert base64.b64decode(body["content"]).decode() == content


_MAIN_PY_SHA = hashlib.sha1(b"def main():\n    return 1\n").hexdigest()
_BAD_BLOB_SHA = "The sha parameter must be exactly 40 characters and contain only [0-9a-f]."


def test_github_blob_refusals(gh_client, gh_admin_h, gh_org):
    """The 422 and the two 404s `get_blob` records, in real's envelope with this route's own
    documentation_url (see backlot.errors.github); `test_github_blob_by_sha` is the 200."""
    c, _ = gh_client
    refusals = [
        ("codebase", "0" * 40, 404, "Not Found"),
        ("codebase", _MAIN_PY_SHA[:7], 422, _BAD_BLOB_SHA),
        ("codebase", _MAIN_PY_SHA[:39], 422, _BAD_BLOB_SHA),
        ("codebase", _MAIN_PY_SHA + "0", 422, _BAD_BLOB_SHA),
        ("codebase", _MAIN_PY_SHA.upper(), 422, _BAD_BLOB_SHA),
        ("codebase", "zzzz", 422, _BAD_BLOB_SHA),
        ("no-such-repo", "zzzz", 404, "Not Found"),
    ]
    answered = {}
    for repo, sha, _, _ in refusals:
        r = c.get(f"/github/repos/{gh_org}/{repo}/git/blobs/{sha}", headers=gh_admin_h)
        answered[repo, sha] = (r.status_code, r.json())
    assert answered == {
        (repo, sha): (
            status,
            {
                "message": message,
                "documentation_url": "https://docs.github.com/rest/git/blobs#get-a-blob",
                "status": str(status),
            },
        )
        for repo, sha, status, message in refusals
    }


def test_github_lists_the_refs_a_client_enumerates_before_it_reads(gh_client, gh_admin_h, gh_org):
    """The two ref LISTINGS, which a client that is handed a repo rather than a sha starts from —
    fsspec's `GithubFileSystem.branches`/`.tags`/`.refs` are these two routes and nothing else.

    A listed branch is real's SHORT branch, not the object `/branches/{branch}` serves: measured
    against api.github.com, an item carries `commit: {sha, url}` and stops there, where the
    single-branch route nests the whole commit under the same key. Serving the longer object here
    would hand a client a field real GitHub never sends.

    Tags are `[]`: a corpus states none, and `[]` is what real answers for a repo with no tags
    (measured against octocat/Hello-World) — a shape a client meets in production rather than a
    mock-only degenerate case, the same reasoning `/statuses/{sha}` is written on.
    """
    c, _ = gh_client
    repo = c.get(f"/github/repos/{gh_org}/codebase", headers=gh_admin_h).json()
    branches = c.get(f"/github/repos/{gh_org}/codebase/branches", headers=gh_admin_h)
    assert branches.status_code == 200
    body = branches.json()
    assert [b["name"] for b in body] == [repo["default_branch"]]
    assert body[0]["protected"] is False
    assert set(body[0]["commit"]) == {"sha", "url"}
    # those three and nothing else: real's item carries none of the `_links`, `protection` and
    # `protection_url` the single-branch route does (psf/requests, `?per_page=1` against `/3.0`)
    assert set(body[0]) == {"name", "commit", "protected"}
    # the one branch is the one `/branches/{branch}` already serves, down to the commit
    single = c.get(f"/github/repos/{gh_org}/codebase/branches/main", headers=gh_admin_h).json()
    assert body[0]["commit"]["sha"] == single["commit"]["sha"]
    assert body[0]["commit"]["url"] == single["commit"]["url"]

    # `?protected=` selects: real answers only the protected branches for a true value, only the
    # unprotected ones for a false one, and all of them for an empty or omitted parameter (`_truthy`
    # carries the measurement). The one branch here is unprotected, so those last two coincide and
    # `_truthy`'s split is the whole rule.
    for value, kept in (("true", 0), ("1", 0), ("yes", 0), ("false", 1), ("0", 1), ("", 1)):
        r = c.get(
            f"/github/repos/{gh_org}/codebase/branches",
            headers=gh_admin_h,
            params={"protected": value},
        )
        assert r.status_code == 200 and len(r.json()) == kept, f"?protected={value!r}"

    tags = c.get(f"/github/repos/{gh_org}/codebase/tags", headers=gh_admin_h)
    assert tags.status_code == 200 and tags.json() == []


def test_github_branch_listing_holds_the_refs_its_pulls_advertise(gh_client, gh_admin_h, gh_org):
    """Every ref the repo's own pulls name is a branch of it.

    Measured on api.github.com (2026-09-03): across pydantic/pydantic, fastapi/fastapi,
    psf/requests, pallets/flask, sqlalchemy/alembic, encode/httpx and jupyter/notebook, all 27 open
    pulls whose head is a branch of the same repo have that head in `/branches`, and every
    `base.ref` any pull names is listed too — including a base that is not the default branch
    (pydantic's `pure-annotation-schema-cache`). A client that resolves a pull's head against the
    listing — to build a ref picker, or to check the ref still exists before reading files at it —
    reads an absent head as a deleted or forked branch, while `head.repo.full_name` in the same
    response says the branch is right here.

    Ordering is real's, ascending by name: `3.0`, `bug/5671`, `init_level_types`, `main`, … on
    psf/requests.
    """
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/diffable"
    pulls = c.get(f"{base}/pulls", headers=gh_admin_h, params={"state": "all"}).json()
    assert pulls, "the listing is built from this repo's pulls; without one this asserts nothing"
    listing = c.get(f"{base}/branches", headers=gh_admin_h)
    assert listing.status_code == 200
    body = listing.json()
    names = [b["name"] for b in body]
    # A fork's head is a branch of the fork, not of this repo, so only a same-repo head counts.
    same_repo = [p for p in pulls if p["head"]["repo"]["full_name"] == f"{gh_org}/diffable"]
    advertised = (
        {"main"} | {p["head"]["ref"] for p in same_repo} | {p["base"]["ref"] for p in pulls}
    )
    assert names == sorted(advertised)
    # an entry stays real's SHORT branch, whatever the listing now holds
    assert all(set(b["commit"]) == {"sha", "url"} and b["protected"] is False for b in body)

    # a name with a slash is a branch like any other, and every route that takes a ref has to
    # carry it: measured on psf/requests, `/branches/bug/5671`, `git/trees/bug/5671`,
    # `/commits/bug/5671` and `?ref=bug/5671` all answer 200. None of those names fit in one path
    # segment, so a route that takes one 404s a branch it holds.
    single = c.get(f"{base}/branches/chore/rename", headers=gh_admin_h)
    assert single.status_code == 200 and single.json()["name"] == "chore/rename"
    for path, params in (
        ("/git/ref/heads/chore/rename", None),
        ("/git/trees/chore/rename", None),
        ("/commits/chore/rename", None),
        ("/statuses/chore/rename", None),
        ("/contents/app.py", {"ref": "chore/rename"}),
    ):
        r = c.get(base + path, headers=gh_admin_h, params=params)
        assert r.status_code == 200, path

    # `?protected=` splits real's three answers, now that there is more than one entry to split:
    # every branch here is unprotected, so a true value selects none and `false` selects all.
    for value, kept in (("true", 0), ("1", 0), ("false", len(names)), ("", len(names))):
        r = c.get(f"{base}/branches", headers=gh_admin_h, params={"protected": value})
        assert r.status_code == 200 and len(r.json()) == kept, f"?protected={value!r}"


def test_github_a_stated_branch_listing_replaces_the_inferred_one(gh_client, gh_admin_h, gh_org):
    """A `subtype: "repo"` record answers for the repo's refs, and the pulls stop being consulted.

    Which branches a repo has is a fact about the repository, and inferring it from pulls is only
    the best available answer when nothing states it — it is right for an open pull's head and
    wrong about 1 time in 5 for a closed one (6 of 28 closed-unmerged heads still exist, measured
    on api.github.com 2026-09-03). A corpus that states the set is not overruled by that guess:
    the open pull below heads a branch the record omits, and the listing omits it too, exactly as
    real does for a pull whose branch was deleted under it.
    """
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/stated-repo"
    listing = c.get(f"{base}/branches", headers=gh_admin_h).json()
    assert [b["name"] for b in listing] == ["release/2026-03", "trunk"]

    pull = c.get(f"{base}/pulls", headers=gh_admin_h, params={"state": "all"}).json()[0]
    assert pull["head"]["ref"] == "never-listed"
    assert c.get(f"{base}/branches/never-listed", headers=gh_admin_h).status_code == 404

    # the repo object reports the stated default branch, not the hardcoded `main`
    assert c.get(base, headers=gh_admin_h).json()["default_branch"] == "trunk"
    assert c.get(f"{base}/branches/trunk", headers=gh_admin_h).status_code == 200


#: Each `?protected=` spelling, `None` for the parameter left off, and the branches it selects.
_PROTECTED_SELECTION = {
    None: None,
    "": None,
    "0": False,
    "f": False,
    "F": False,
    "false": False,
    "FALSE": False,
    "off": False,
    "OFF": False,
    "1": True,
    "t": True,
    "true": True,
    "TRUE": True,
    "yes": True,
    "banana": True,
    "no": True,
    "n": True,
    "00": True,
    "False": True,
    "fAlSe": True,
    "Off": True,
    "oFF": True,
    "0 ": True,
    " false": True,
    "f ": True,
    "false ": True,
    " off ": True,
    " true ": True,
}


def test_github_protected_filter_matches_measured_values(gh_client, gh_admin_h, gh_org):
    """Each entry is the selection real answered for that spelling on fastapi/fastapi (the date and
    the method are :func:`backlot.routers.github._truthy`'s). The fixture holds one protected
    branch and one unprotected one, so the three answers are distinct.
    """
    c, _ = gh_client
    expected = {
        None: [("release/2026-03", False), ("trunk", True)],
        False: [("release/2026-03", False)],
        True: [("trunk", True)],
    }
    answered = {}
    for value in _PROTECTED_SELECTION:
        params = {} if value is None else {"protected": value}
        response = c.get(
            f"/github/repos/{gh_org}/stated-repo/branches", headers=gh_admin_h, params=params
        )
        answered[value] = (
            response.status_code,
            [(b["name"], b["protected"]) for b in response.json()],
        )
    assert answered == {
        value: (200, expected[selection]) for value, selection in _PROTECTED_SELECTION.items()
    }


def test_github_stated_protection_decides_the_filter_and_the_protection_object(
    gh_client, gh_admin_h, gh_org
):
    """`?protected=` selects ahead of the page cut once a corpus states which branches are
    protected, and the same stated bit decides `protection.enabled` on the branch object. Which
    branches each value selects is `test_github_protected_filter_matches_measured_values`.

    `protection.enabled` reports CLASSIC protection where `protected` covers any mechanism, and a
    stated bit is read as the classic one — measured 2026-09-03, see
    :func:`backlot.routers.github.get_branch`.
    """
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/stated-repo/branches"

    def next_url(params):
        response = c.get(url, headers=gh_admin_h, params=params)
        assert response.status_code == 200, response.text
        links = _link_rels(response.headers["Link"])
        assert set(links) == {"next", "last"}
        assert links["next"] == links["last"]
        assert links["last"].endswith("page=2")
        return links["next"]

    # real's six members on EVERY branch, protected or not, and PyGithub's `Branch` declares the
    # three this used to omit
    single = c.get(f"{url}/trunk", headers=gh_admin_h).json()
    slashed = c.get(f"{url}/release/2026-03", headers=gh_admin_h).json()
    keys = {"name", "commit", "_links", "protected", "protection", "protection_url"}
    assert set(single) == keys and set(slashed) == keys
    assert single["protected"] is True and single["protection"]["enabled"] is True
    assert slashed["protected"] is False and slashed["protection"]["enabled"] is False
    # real's empty block either way: a corpus records no CI
    empty = {"enforcement_level": "off", "contexts": [], "checks": []}
    assert single["protection"] == {"enabled": True, "required_status_checks": empty}
    assert slashed["protection"] == {"enabled": False, "required_status_checks": empty}

    # a slash stays a slash in all three urls, unescaped, as real spells them
    self_url = slashed["_links"]["self"]
    assert self_url.split("testserver", 1)[1] == f"{url}/release/2026-03"
    assert slashed["protection_url"] == f"{self_url}/protection"
    assert slashed["_links"]["html"] == (
        f"https://github.com/{gh_org}/stated-repo/tree/release/2026-03"
    )
    # `self` resolves to this same object, which is the point of serving it
    assert c.get(self_url.split("testserver", 1)[1], headers=gh_admin_h).json() == slashed

    # `protection_url` reaches a route, and that route answers real's 404 for a caller without
    # repo-admin rights (psf/requests `main` and `3.0`). The slashed name pins the route ORDER:
    # real reads the trailing `/protection` as the route even after a slashed name
    # (`/branches/bug/5671/protection` answers this anchor, and `bug/5671` is a branch).
    for name in ("trunk", "release/2026-03"):
        r = c.get(f"{url}/{name}/protection", headers=gh_admin_h)
        assert r.status_code == 404, name
        assert r.json() == {
            "message": "Not Found",
            "documentation_url": (
                "https://docs.github.com/rest/branches/branch-protection#get-branch-protection"
            ),
            "status": "404",
        }, name

    # that handler resolves nothing, so the router-wide dependencies are what answer for the
    # credential, the owner and the version — an unauthenticated 404 would confirm the route
    prot = f"{url}/trunk/protection"
    bad_token = {"Authorization": "Bearer usr-not-a-real-token"}
    old_version = {**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"}
    wrong_owner = "/github/repos/not-the-owner/stated-repo/branches/trunk/protection"
    assert c.get(prot).status_code == 401
    assert c.get(prot, headers=bad_token).status_code == 401
    assert c.get(prot, headers=old_version).status_code == 400
    assert c.get(wrong_owner, headers=gh_admin_h).status_code == 404

    # the selection happens ahead of the page cut, and a page url spells out only a parameter the
    # caller sent, an empty value included (`list_branches` and `_echo` carry the measurements)
    # `trunk` sorts second, so selecting it on page one also rules out filtering AFTER the cut.
    for value, expected in (("f", [("release/2026-03", False)]), ("False", [("trunk", True)])):
        params = {"protected": value, "per_page": 1}
        paged = c.get(url, headers=gh_admin_h, params=params)
        assert paged.status_code == 200, paged.text
        assert [(b["name"], b["protected"]) for b in paged.json()] == expected
        assert "Link" not in paged.headers, "the filtered listing has only one page"
        past_last = c.get(url, headers=gh_admin_h, params={**params, "page": 2})
        assert past_last.status_code == 200 and past_last.json() == []
    assert "protected=&" in next_url({"protected": "", "per_page": 1})
    assert "protected" not in next_url({"per_page": 1})


@pytest.mark.parametrize(
    "route, names",
    [("branches", ["release/2026-03", "trunk"]), ("tags", ["v1.0", "v1.1"])],
)
def test_github_ref_listings_page_like_every_other_listing(
    gh_client, gh_admin_h, gh_org, route, names
):
    """`/branches` and `/tags` honour `per_page` and send the `Link` the rest of the router sends.

    Neither listing reports a total, so `next` is the only way a client learns there is a second
    page at all — the reason the header is not optional here.
    """
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/stated-repo/{route}"
    first = c.get(url, headers=gh_admin_h, params={"per_page": 1})
    assert [x["name"] for x in first.json()] == names[:1]
    assert set(_link_rels(first.headers["Link"])) == {"next", "last"}

    nxt = _link_rels(first.headers["Link"])["next"]
    second = c.get(nxt.split("testserver", 1)[1], headers=gh_admin_h)
    assert [x["name"] for x in second.json()] == names[1:]
    assert {"prev", "first"} <= set(_link_rels(second.headers["Link"]))

    # one page carries no Link at all, as real sends none
    assert "Link" not in c.get(url, headers=gh_admin_h).headers


@pytest.mark.parametrize(
    "route, total",
    [
        ("repos/{org}/gateway/issues/{gw}/comments", 1),
        ("repos/{org}/diffable/pulls/{declared}/comments", 2),
        ("repos/{org}/gateway/pulls/{gw}/reviews", 1),
        ("repos/{org}/gateway/pulls/{gw}/commits", 1),
        ("repos/{org}/codebase/collaborators", 8),
        ("orgs/{org}/teams", 12),
        ("repos/{org}/codebase/teams", 1),
        ("repos/{org}/gateway/statuses/{sha}", 0),
    ],
)
def test_github_sub_resource_listings_page_and_answer_an_empty_page(
    gh_client, gh_admin_h, gh_org, route, total
):
    """Every list route here honours `page`/`per_page` and stops at the end of the listing.

    A listing does not have to span a page for a client to see the difference: real answers `[]`
    past the last page where a route that ignores `page` serves its first page forever. Measured on
    api.github.com on 2026-09-04 — `psf/requests/pulls/7616/commits` holds one commit, and
    `?per_page=1&page=1` answers it where `page=99` answers nothing; the six collaborators of a
    repository the author administers answer the same way, and `kubernetes/kubernetes`'s legacy
    `/statuses/{sha}` pages at `per_page=1` with a `Link`. So a walk that increments `page` until
    the answer is empty — the way a listing that reports no total is paged — terminates on real. It
    did not here, and `/pulls/{n}/commits` and `/repos/{o}/{r}/teams` were the worst of it: their
    single item repeated without end.
    """
    c, _ = gh_client
    gw = synth.github_number("gh-pr-1")
    sha = c.get(f"/github/repos/{gh_org}/gateway/pulls/{gw}", headers=gh_admin_h).json()["head"][
        "sha"
    ]
    url = "/github/" + route.format(
        org=gh_org, gw=gw, declared=synth.github_number("gh-diff-pr-declared"), sha=sha
    )
    full = c.get(url, headers=gh_admin_h).json()
    assert len(full) == total, "the listing this walk is measured against"

    walked, page = [], 1
    while page <= total + 2:
        body = c.get(url, headers=gh_admin_h, params={"per_page": 1, "page": page}).json()
        if not body:
            break
        assert len(body) == 1, f"page {page} served more than the per_page asked for"
        walked += body
        page += 1
    else:
        pytest.fail("no page of this listing is empty, so a walk of it never terminates")
    assert walked == full  # every item once, in the order the unpaged listing has them

    first = c.get(url, headers=gh_admin_h, params={"per_page": 1})
    if total > 1:
        rels = _link_rels(first.headers["Link"])
        assert set(rels) == {"next", "last"}
        assert rels["last"].endswith(f"page={total}")
    else:
        assert "Link" not in first.headers  # a single page carries none, as real sends none


@pytest.mark.parametrize("route", ["pulls", "issues"])
def test_github_a_page_url_echoes_only_the_filters_the_caller_sent(
    gh_client, gh_admin_h, gh_org, route
):
    """A next-page url spells out a listing's filter only when the request carried it (`_echo`).

    `state` defaults to `open`, so a url echoing it is narrower than the one the caller called: a
    client walking `state=all` by following `next` would lose the closed rows from page 2 on.

    Both listings that take a `state`, since each applies the default itself: `/issues` serves the
    repo's pulls as rows too, the way real does, so `diffable` pages it without a fixture of its own.
    """
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/diffable/{route}"

    def next_url(params):
        r = c.get(url, headers=gh_admin_h, params={"per_page": 1, **params})
        return _link_rels(r.headers["Link"])["next"]

    assert "state" not in next_url({})
    assert "state=open" in next_url({"state": "open"})
    assert "state=all" in next_url({"state": "all"})


def test_github_a_stated_repo_serves_its_tags(gh_client, gh_admin_h, gh_org):
    """`/tags` answers what the corpus states rather than `[]`.

    Real's item carries `name`, `commit: {sha, url}`, `zipball_url`, `tarball_url` and `node_id`,
    with the archive urls spelling the ref out as `refs/tags/{name}` (measured on psf/requests).
    A tag also becomes a ref: `git/ref/tags/{name}` resolves one that exists.
    """
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/stated-repo"
    tags = c.get(f"{base}/tags", headers=gh_admin_h).json()
    assert [t["name"] for t in tags] == ["v1.0", "v1.1"]
    assert set(tags[0]) == {"name", "commit", "zipball_url", "tarball_url", "node_id"}
    assert set(tags[0]["commit"]) == {"sha", "url"}
    assert tags[0]["zipball_url"].endswith("/zipball/refs/tags/v1.0")
    assert c.get(f"{base}/git/ref/tags/v1.0", headers=gh_admin_h).status_code == 200
    assert c.get(f"{base}/git/ref/tags/v9.9", headers=gh_admin_h).status_code == 404

    # Real takes a tag wherever it takes a branch, measured on psf/requests with `v2.34.2`:
    # `/commits/{tag}`, `git/trees/{tag}`, `/statuses/{tag}` and `/contents/{path}?ref={tag}` all
    # answer 200. A tag that resolved on `/tags` and nowhere else is a ref a client is offered and
    # cannot read at — `GithubFileSystem.refs` offers it and `fs.ls("", sha=<tag>)` then raises.
    for path, params in (
        ("/commits/v1.0", None),
        ("/git/trees/v1.0", None),
        ("/statuses/v1.0", None),
        ("/contents/main.py", {"ref": "v1.0"}),
    ):
        assert c.get(base + path, headers=gh_admin_h, params=params).status_code == 200, path
    # and it resolves to the same commit every other ref of this repo does
    head = c.get(f"{base}/branches/trunk", headers=gh_admin_h).json()["commit"]["sha"]
    assert c.get(f"{base}/commits/v1.0", headers=gh_admin_h).json()["sha"] == head
    # a repo that states none still answers [], which is what real gives a repo with no tags
    assert c.get(f"/github/repos/{gh_org}/diffable/tags", headers=gh_admin_h).json() == []


def test_github_a_forked_pulls_head_is_not_a_branch_of_the_base_repo(gh_client, gh_admin_h, gh_org):
    """A pull from a fork names a branch of the FORK, so the base repo does not list it.

    Real spells the difference in the pull itself: `head.repo.full_name` is the fork and
    `head.label` carries the fork's owner, not the base repo's — measured on pydantic/pydantic,
    where an outside pull reports `chenlichao:fix/…` against `head.repo.full_name`
    `chenlichao/pydantic`. Without a way to state that, every pull looked same-repo and its head
    became a branch here.
    """
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/diffable"
    pulls = c.get(f"{base}/pulls", headers=gh_admin_h, params={"state": "all"}).json()
    forked = next(p for p in pulls if p["head"]["ref"] == "fix/from-a-fork")
    assert forked["head"]["repo"]["full_name"] == "outsider/diffable"
    assert forked["head"]["label"] == "outsider:fix/from-a-fork"
    assert forked["base"]["label"] == f"{gh_org}:main"  # the base is still this repo's

    names = [b["name"] for b in c.get(f"{base}/branches", headers=gh_admin_h).json()]
    assert "fix/from-a-fork" not in names
    assert c.get(f"{base}/branches/fix/from-a-fork", headers=gh_admin_h).status_code == 404

    # `head_repo` naming THIS repo is not a fork — a corpus reaches it by writing its own org as
    # the owner, and reading any stated `head_repo` as a fork made that pull advertise a head the
    # listing then 404d: the contradiction this whole change set removes, from a record the schema
    # accepts.
    own = next(p for p in pulls if p["head"]["ref"] == "chore/own-head-repo")
    assert own["head"]["repo"]["full_name"] == f"{gh_org}/diffable"
    assert own["head"]["label"] == f"{gh_org}:chore/own-head-repo"
    assert "chore/own-head-repo" in names
    assert c.get(f"{base}/branches/chore/own-head-repo", headers=gh_admin_h).status_code == 200

    # Each end names its repository's owner as `user` and sends that repository as `repo`. The
    # measurement is the one `_fork_repo_obj` records.
    repository = c.get(base, headers=gh_admin_h).json()
    unstated = next(p for p in pulls if p["head"]["ref"] == "fix/argv")
    single = c.get(f"{base}/pulls/{forked['number']}", headers=gh_admin_h).json()
    for pull in (forked, own, unstated, single):
        assert pull["base"]["user"] == repository["owner"]
        assert pull["base"]["repo"] == repository
    for pull in (own, unstated):
        assert pull["head"]["user"] == repository["owner"]
        assert pull["head"]["repo"] == repository
    assert single["head"] == forked["head"]
    fork = forked["head"]["repo"]
    assert forked["head"]["user"] == fork["owner"]
    assert (fork["owner"]["login"], fork["owner"]["type"]) == ("outsider", "User")
    assert fork["owner"]["login"] != forked["user"]["login"]  # not the author, whose fork it isn't
    assert (fork["name"], fork["fork"], fork["private"]) == (
        "diffable",
        True,
        repository["private"],
    )
    assert fork["clone_url"] == "https://github.com/outsider/diffable.git"
    assert fork["id"] != repository["id"]


def test_github_a_fork_owner_is_one_account_across_the_pulls_from_it(tmp_path):
    s = build_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": f"gh-{head}",
                "repo": "forked",
                "subtype": "pull_request",
                "title": head,
                "content": "body",
                "visibility": "public",
                "author_email": author,
                "state": "open",
                "head": head,
                "head_repo": "ava/forked",
                "base": "main",
            }
            # a pull from `ava/forked` by its owner, and one by bob
            for head, author in (("a", "ava@acme.com"), ("b", "bob@acme.com"))
        ],
    )
    with client_for(s, reload=True) as c:
        admin = {"Authorization": f"Bearer {s.admin_token}"}
        org = c.get("/_meta/users", headers=admin).json()["org"]
        pulls = c.get(f"/github/repos/{org}/forked/pulls", headers=admin).json()
    own, hers = sorted(pulls, key=lambda p: p["head"]["ref"])
    assert own["head"]["user"] == own["user"]  # the author owns the fork
    assert hers["head"]["user"] == own["user"]  # the same fork, another author's pull
    assert hers["head"]["repo"] == own["head"]["repo"]


def test_github_branch_listing_omits_a_merged_pulls_head_ref(client, admin_h, org):
    """A merged pull's head branch is gone; its base branch is not.

    The one place a listing built from pulls must NOT hold what a pull advertises. Measured on
    api.github.com (2026-09-03): 0 of 54 merged same-repo head refs across ten repos appear in
    `/branches`, while every base ref does. Listing them would trade the divergence this listing
    closes for a rarer one.
    """
    pulls = client.get(
        f"/github/repos/{org}/gateway/pulls", headers=admin_h, params={"state": "all"}
    ).json()
    merged = [p for p in pulls if p["merged_at"]]
    assert merged, "gateway's pull is merged; without one this asserts nothing"
    listing = client.get(f"/github/repos/{org}/gateway/branches", headers=admin_h).json()
    names = [b["name"] for b in listing]
    for pull in merged:
        assert pull["head"]["ref"] not in names
        assert pull["base"]["ref"] in names


def test_github_branch_listing_is_scoped_to_the_caller(gh_client, gh_user_tokens, gh_org):
    """Built from the pulls the caller can see, so a branch only a restricted pull names is not one
    they are told about — the rule `/user/repos` already answers repo existence by."""
    c, _ = gh_client
    bob = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}  # not in 'people'
    hana = {"Authorization": f"Bearer {gh_user_tokens['hana@acme.com']}"}
    url = f"/github/repos/{gh_org}/diffable/branches"
    assert "hana/key-rotation" in [b["name"] for b in c.get(url, headers=hana).json()]
    assert "hana/key-rotation" not in [b["name"] for b in c.get(url, headers=bob).json()]
    assert c.get(f"{url}/hana/key-rotation", headers=hana).status_code == 200
    assert c.get(f"{url}/hana/key-rotation", headers=bob).status_code == 404


def test_github_a_name_the_branch_listing_omits_is_not_a_ref(gh_client, gh_admin_h, gh_org):
    """ "Does this name exist" is one answer across every route that takes a ref.

    Measured on psf/requests (2026-09-03) for a name no branch listing holds: `/branches/{name}`
    404, `git/ref/heads/{name}` 404, `git/trees/{name}` 404, `/statuses/{name}` 404,
    `/contents/{path}?ref=` 404, and `/commits/{name}` **422** carrying
    `No commit found for SHA: {name}` — not the 404 the other five give. A 40-hex sha naming
    nothing gets those same answers, so a well-formed sha is not a way in.

    `/statuses/{ref}` still answers `[]` for a ref that DOES exist (measured: `/statuses/main` on
    psf/requests) — a corpus records no CI, and that empty list is a shape a client meets in
    production. What changes is only whether the ref was ever named.

    Answering 200 for a name nobody stated made "which branches does this repo have" resolve three
    different ways depending on which route was asked.
    """
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/diffable"
    for ghost in ("totally-made-up", "0" * 40):
        assert c.get(f"{base}/branches/{ghost}", headers=gh_admin_h).status_code == 404, ghost
        assert c.get(f"{base}/git/ref/heads/{ghost}", headers=gh_admin_h).status_code == 404, ghost
        assert c.get(f"{base}/git/trees/{ghost}", headers=gh_admin_h).status_code == 404, ghost
        assert c.get(f"{base}/statuses/{ghost}", headers=gh_admin_h).status_code == 404, ghost
        r = c.get(f"{base}/contents/app.py", headers=gh_admin_h, params={"ref": ghost})
        assert r.status_code == 404, ghost
        # real's own body for a ref it has no object for, which is NOT the generic "Not Found"
        # every other 404 here carries (measured on psf/requests)
        assert r.json()["message"] == f"No commit found for the ref {ghost}"
        assert r.json()["documentation_url"] == "https://docs.github.com/v3/repos/contents/"
        commit = c.get(f"{base}/commits/{ghost}", headers=gh_admin_h)
        assert commit.status_code == 422, ghost
        assert commit.json()["message"] == f"No commit found for SHA: {ghost}"


def test_github_ref_prefixes_and_sha_abbreviations_match_real(gh_client, gh_admin_h, gh_org):
    """Ref prefixes (`refs/heads/`, `heads/`, `refs/tags/`, `tags/`), sha prefixes of 5+ chars
    and upper-case shas resolve across routes as `backlot.routers.github._resolve_commit_ish`
    records; 4-char sha prefixes and upper-case branch names are refused.
    """
    c, _ = gh_client
    stated = f"/github/repos/{gh_org}/stated-repo"
    sha = c.get(f"{stated}/commits/trunk", headers=gh_admin_h).json()["sha"]
    table = {
        "trunk": (200, 200, 200, 200, 200),
        "release/2026-03": (200, 200, 200, 200, 200),
        "refs/heads/trunk": (200, 200, 200, 200, 200),
        "refs/heads/release/2026-03": (200, 200, 200, 200, 200),
        "heads/trunk": (200, 200, 200, 200, 404),
        "v1.0": (200, 200, 200, 200, 404),
        "refs/tags/v1.0": (200, 200, 200, 200, 404),
        "tags/v1.0": (422, 200, 422, 200, 404),
        "tags/v9.9": (422, 404, 404, 404, 404),
        sha: (200, 200, 200, 200, 404),
        sha[:5]: (200, 200, 200, 200, 404),
        sha[:7]: (200, 200, 200, 200, 404),
        sha.upper(): (200, 200, 200, 200, 404),
        sha[:7].upper(): (200, 200, 200, 200, 404),
        sha[:4]: (422, 404, 404, 404, 404),
        "TRUNK": (422, 404, 404, 404, 404),
        "refs/heads/TRUNK": (422, 404, 404, 404, 404),
    }
    got = {}
    for ref in table:
        got[ref] = (
            c.get(f"{stated}/commits/{ref}", headers=gh_admin_h).status_code,
            c.get(
                f"{stated}/contents/main.py", headers=gh_admin_h, params={"ref": ref}
            ).status_code,
            c.get(f"{stated}/git/trees/{ref}", headers=gh_admin_h).status_code,
            c.get(f"{stated}/statuses/{ref}", headers=gh_admin_h).status_code,
            c.get(f"{stated}/branches/{ref}", headers=gh_admin_h).status_code,
        )
    assert got == table

    # `/branches/refs/heads/{branch}` resolves to the branch itself, and commit sha prefixes
    # expand to the full 40-hex lower-case sha (for both repo and pull commits).
    assert (
        c.get(f"{stated}/branches/refs/heads/trunk", headers=gh_admin_h).json()["name"] == "trunk"
    )
    assert c.get(f"{stated}/commits/{sha[:7]}", headers=gh_admin_h).json()["sha"] == sha
    assert c.get(f"{stated}/commits/{sha.upper()}", headers=gh_admin_h).json()["sha"] == sha
    pull_sha = c.get(f"{stated}/pulls", headers=gh_admin_h).json()[0]["head"]["sha"]
    assert c.get(f"{stated}/commits/{pull_sha[:7]}", headers=gh_admin_h).json()["sha"] == pull_sha

    bad_tree = c.get(f"{stated}/git/trees/tags/v1.0", headers=gh_admin_h)
    assert bad_tree.json()["message"] == (
        "Invalid object requested. SHA must identify a commit or a tree."
    )
    bad_commit = c.get(f"{stated}/commits/tags/v1.0", headers=gh_admin_h)
    assert bad_commit.json()["message"] == "No commit found for SHA: tags/v1.0"

    # `/readme?ref=` shares `_require_ref` with `/contents`.
    codebase = f"/github/repos/{gh_org}/codebase"
    cb_sha = c.get(f"{codebase}/commits/main", headers=gh_admin_h).json()["sha"]
    readme_table = {
        "main": 200,
        "refs/heads/main": 200,
        "heads/main": 200,
        cb_sha[:7]: 200,
        cb_sha[:12].upper(): 200,
        cb_sha[:4]: 404,
        "refs/heads/MAIN": 404,
        "MAIN": 404,
    }
    readme_got = {
        ref: c.get(f"{codebase}/readme", headers=gh_admin_h, params={"ref": ref}).status_code
        for ref in readme_table
    }
    assert readme_got == readme_table


def test_github_readme_refuses_a_tags_ref_that_contents_resolves(tmp_path):
    """`contents` resolves `tags/{tag}`, while `readme` and `readme/{dir}` refuse it with real's
    `No commit found for the ref` 404 (see `backlot.routers.github._resolve_commit_ish`).
    """
    records = [
        {
            "source_type": "github",
            "subtype": "repo",
            "repo": "tagged-repo",
            "default_branch": "main",
            "branches": [{"name": "main"}],
            "tags": ["v1.0"],
        },
        *(
            {
                "source_type": "github",
                "subtype": "file",
                "doc_id": f"file-{i}",
                "repo": "tagged-repo",
                "path": path,
                "content": "# hello\n",
                "readers": ["ava@acme.com"],
            }
            for i, path in enumerate(("README.md", "docs/README.md"))
        ),
    ]
    s = tiny_corpus(tmp_path, records)
    with client_for(s, reload=True) as c:
        h = {"Authorization": f"Bearer {s.admin_token}"}
        org = c.get("/_meta/users", headers=h).json()["org"]
        base = f"/github/repos/{org}/tagged-repo"
        got = {}
        for ref in ("refs/tags/v1.0", "tags/v1.0"):
            got[ref] = [
                (r.status_code, r.json().get("message"))
                for r in (
                    c.get(f"{base}/{path}", headers=h, params={"ref": ref})
                    for path in ("contents/README.md", "readme", "readme/docs")
                )
            ]
        missing = (404, "No commit found for the ref tags/v1.0")
        assert got == {
            "refs/tags/v1.0": [(200, None)] * 3,
            "tags/v1.0": [(200, None), missing, missing],
        }


def test_github_git_ref_resolves_a_pulls_own_ref(gh_client, gh_admin_h, gh_org):
    """`refs/pull/{n}/head` and `…/merge` are refs real GitHub serves for a pull that exists, and
    404s for a number that does not — measured on pydantic/pydantic, where #13686 answers both and
    #999999 answers neither. Holding this route to branches alone would 404 a ref real resolves."""
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/diffable"
    num = c.get(f"{base}/pulls", headers=gh_admin_h, params={"state": "all"}).json()[0]["number"]
    for suffix in ("head", "merge"):
        r = c.get(f"{base}/git/ref/pull/{num}/{suffix}", headers=gh_admin_h)
        assert r.status_code == 200, suffix
        assert r.json()["ref"] == f"refs/pull/{num}/{suffix}"
    assert c.get(f"{base}/git/ref/pull/999999/head", headers=gh_admin_h).status_code == 404
    # the same number in other digits, or with a leading zero, names no ref (see `_ref_exists`)
    digits = str(num)
    for spelling in (
        digits.translate(str.maketrans("0123456789", "０１２３４５６７８９")),
        digits.translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")),
        f"0{digits}",
    ):
        for suffix in ("head", "merge"):
            r = c.get(f"{base}/git/ref/pull/{spelling}/{suffix}", headers=gh_admin_h)
            assert r.status_code == 404, (spelling, suffix)
    # this repo states no tags and `/tags` says so, so a tag ref cannot resolve either
    assert c.get(f"{base}/git/ref/tags/v1", headers=gh_admin_h).status_code == 404

    # `…/merge` exists only while the pull is OPEN — real drops the merge ref once the pull is
    # closed: on psf/requests #7616 (merged) and #7589 (closed, unmerged) answer 404 there and 200
    # on `…/head`, where open #7586 answers 200 on both. The pull above is open, which is why the
    # merged one below has to be asked separately.
    merged = f"/github/repos/{gh_org}/gateway"
    n = c.get(merged + "/pulls", headers=gh_admin_h, params={"state": "all"}).json()[0]
    assert n["merged_at"], "gateway's pull is merged; without one this asserts nothing"
    assert c.get(f"{merged}/git/ref/pull/{n['number']}/head", headers=gh_admin_h).status_code == 200
    assert (
        c.get(f"{merged}/git/ref/pull/{n['number']}/merge", headers=gh_admin_h).status_code == 404
    )


def test_github_a_ref_check_reads_the_repos_pulls_once(gh_client, gh_admin_h, gh_org):
    """The routes that ask whether a ref exists read the pulls behind that answer once.

    `_resolve_commit_ish` checks the branch names and commit shas together, and both are derived
    from the same rows — so fetching them separately ran the ACL-joined pull scan twice for every
    `/commits`, `git/trees`, `/statuses` and `?ref=` request. Counted rather than described,
    because nothing else in the suite fails when it doubles.

    The pull scan only; the repo's own row is a primary-key lookup and is not what this counts.
    """
    c, _ = gh_client
    conn = c.app.state.conn
    base = f"/github/repos/{gh_org}/diffable"

    def pull_scans(path, **kw) -> int:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            assert c.get(base + path, headers=gh_admin_h, **kw).status_code == 200
        finally:
            conn.set_trace_callback(None)
        return sum("kind = 'pull_request'" in q for q in statements)

    assert pull_scans("/branches") == 1
    assert pull_scans("/commits/main") == 1
    assert pull_scans("/git/trees/main") == 1
    assert pull_scans("/statuses/main") == 1
    assert pull_scans("/contents/app.py", params={"ref": "main"}) == 1


def test_github_a_type_that_keeps_nothing_reads_no_repository_acl(gh_client, gh_admin_h, gh_org):
    """`type=forks` and `type=member` answer an empty page without reading one repository's ACL.

    The two keep nothing here (every repository is the organization's own, `fork: false`), and
    their filter does not look at the flag the ACL read computes, so reading it is a query per
    visible repository whose every row is then discarded. `type=public` reads all of them because
    its answer does depend on the flag, and a request selecting on nothing reads the page alone.

    Counted rather than described: the page is the same either way, so nothing else in the suite
    fails when the reads come back.
    """
    c, _ = gh_client
    conn = c.app.state.conn
    listing = f"/github/orgs/{gh_org}/repos"

    def acl_reads(**params) -> tuple[int, int]:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            r = c.get(listing, headers=gh_admin_h, params={"per_page": 2, **params})
            assert r.status_code == 200, r.text
        finally:
            conn.set_trace_callback(None)
        return len(r.json()), sum("a.principal_type = 'org'" in q for q in statements)

    visible = len(c.get(listing, headers=gh_admin_h, params={"per_page": 100}).json())
    assert visible > 2, visible  # else a per-page read and a per-repository one cannot differ
    assert acl_reads() == (2, 2)
    assert acl_reads(type="sources") == (2, 2)
    assert acl_reads(type="public") == (2, visible)
    assert acl_reads(type="forks") == (0, 0)
    assert acl_reads(type="member") == (0, 0)


def test_github_branch_and_commit_resolve_tree(gh_client, gh_admin_h, gh_org):
    c, _ = gh_client
    branch = c.get(f"/github/repos/{gh_org}/codebase/branches/main", headers=gh_admin_h).json()
    tree_sha = branch["commit"]["commit"]["tree"]["sha"]
    commit_sha = branch["commit"]["sha"]
    # A ref standing for a commit RESOLVES to it. Real answers `/commits/main` with the branch's
    # own commit sha — the value `/branches/main` reports under `commit.sha` (psf/requests:
    # `dae7ef63…` from both) — and carries that sha in `url` and `node_id`. Echoing the name back
    # as the sha handed a client pinning to `/commits/main` a sha no other route would accept.
    by_name = c.get(f"/github/repos/{gh_org}/codebase/commits/main", headers=gh_admin_h).json()
    assert by_name["sha"] == commit_sha
    assert by_name["url"].endswith(f"/commits/{commit_sha}")
    commit = c.get(
        f"/github/repos/{gh_org}/codebase/commits/{commit_sha}", headers=gh_admin_h
    ).json()
    assert commit["commit"]["tree"]["sha"] == tree_sha
    # the tree sha resolved from branch/commit is itself a valid `ref` for git/trees
    tree = c.get(f"/github/repos/{gh_org}/codebase/git/trees/{tree_sha}", headers=gh_admin_h).json()
    assert tree["sha"] == tree_sha
    assert {e["path"] for e in tree["tree"]}


def test_github_branch_and_commit_routes_leave_published_subresources_unserved(
    gh_client, gh_admin_h, gh_org
):
    """Published operations under `branches/{branch}/` and `commits/{sha}/` are left to
    :func:`backlot.routers.github.refuse_an_unserved_operation` and the router's 404, while slashed
    branch names and non-published suffixes still reach
    :func:`backlot.routers.github.get_branch` and :func:`backlot.routers.github.get_commit`
    (see :class:`backlot.routers.github._GreedyPathRoute`).
    """
    c, _ = gh_client
    repo = f"/github/repos/{gh_org}/stated-repo"
    sha = c.get(f"{repo}/branches/trunk", headers=gh_admin_h).json()["commit"]["sha"]

    unserved_404 = (
        404,
        {
            "message": "Not Found",
            "documentation_url": "https://docs.github.com/rest",
            "status": "404",
        },
    )
    branch_404 = (
        404,
        {
            "message": "Branch not found",
            "documentation_url": "https://docs.github.com/rest/branches/branches#get-a-branch",
            "status": "404",
        },
    )

    protection_reads = (
        "enforce_admins",
        "required_pull_request_reviews",
        "required_signatures",
        "required_status_checks",
        "required_status_checks/contexts",
        "restrictions",
        "restrictions/apps",
        "restrictions/teams",
        "restrictions/users",
    )
    commit_reads = (
        "branches-where-head",
        "check-runs",
        "check-suites",
        "comments",
        "pulls",
        "status",
        "statuses",
    )
    protection_writes = (
        ("enforce_admins", ("DELETE", "POST")),
        ("required_pull_request_reviews", ("DELETE", "PATCH")),
        ("required_signatures", ("DELETE", "POST")),
        ("required_status_checks", ("DELETE", "PATCH")),
        ("required_status_checks/contexts", ("DELETE", "POST", "PUT")),
        ("restrictions", ("DELETE",)),
        ("restrictions/apps", ("DELETE", "POST", "PUT")),
        ("restrictions/teams", ("DELETE", "POST", "PUT")),
        ("restrictions/users", ("DELETE", "POST", "PUT")),
    )

    rows = [
        *(
            ("GET", f"/branches/{branch}/protection/{sub}", unserved_404)
            for branch in ("trunk", "release/2026-03")
            for sub in protection_reads
        ),
        *(
            ("GET", f"/commits/{ref}/{sub}", unserved_404)
            for ref in (sha, "release/2026-03")
            for sub in commit_reads
        ),
        *(
            (method, f"/branches/{branch}/protection/{sub}", unserved_404)
            for branch in ("trunk", "release/2026-03")
            for sub, methods in protection_writes
            for method in methods
        ),
        *(
            ("POST", f"/branches/{branch}/rename", unserved_404)
            for branch in ("trunk", "release/2026-03")
        ),
        *(("POST", f"/commits/{ref}/comments", unserved_404) for ref in (sha, "release/2026-03")),
        *(
            (method, f"/branches/{branch}/protection", unserved_404)
            for branch in ("trunk", "release/2026-03")
            for method in ("DELETE", "PUT")
        ),
        ("GET", "/branches/release/2026-03/nosuchthing", branch_404),
        ("GET", "/branches/trunk/rename", branch_404),
        ("GET", "/branches/release/2026-03/rename", branch_404),
        ("GET", "/branches/release/2026-03/protection/nosuch", branch_404),
        ("GET", "/branches/trunk/protection/ENFORCE_ADMINS", branch_404),
        (
            "GET",
            "/commits/release/2026-03/nosuchthing",
            (
                422,
                {
                    "message": "No commit found for SHA: release/2026-03/nosuchthing",
                    "documentation_url": "https://docs.github.com/rest/commits/commits#get-a-commit",
                    "status": "422",
                },
            ),
        ),
    ]

    answered = {}
    expected = {}
    for method, path, want in rows:
        r = c.request(method, repo + path, headers=gh_admin_h)
        answered[(method, path)] = (r.status_code, r.json())
        expected[(method, path)] = want
    assert answered == expected

    # Existing slashed branch and commit refs still resolve.
    assert c.get(f"{repo}/branches/release/2026-03", headers=gh_admin_h).status_code == 200
    assert c.get(f"{repo}/commits/release/2026-03", headers=gh_admin_h).status_code == 200

    # The 16 unserved reads are refused for a missing credential ahead of the API version.
    bad_version = {"X-GitHub-Api-Version": "1999-01-01"}
    anon_answered = {}
    anon_expected = {}
    for path in (
        *(f"/branches/release/2026-03/protection/{sub}" for sub in protection_reads),
        *(f"/commits/release/2026-03/{sub}" for sub in commit_reads),
    ):
        r = c.get(repo + path, headers=bad_version)
        anon_answered[path] = (
            r.status_code,
            r.json()["message"],
            "x-github-api-version-selected" in r.headers,
        )
        anon_expected[path] = (401, "Requires authentication", False)
    assert anon_answered == anon_expected


def test_github_readme_real_content(gh_client, gh_admin_h, gh_org):
    c, _ = gh_client
    body = c.get(f"/github/repos/{gh_org}/codebase/readme", headers=gh_admin_h).json()
    text = "# codebase\n\nCore service source, browsable via the tree/contents API.\n"
    assert base64.b64decode(body["content"]).decode() == text
    assert body["sha"] == hashlib.sha1(text.encode()).hexdigest()


def test_github_file_excluded_from_issues_and_pulls(gh_client, gh_admin_h, gh_org):
    c, _ = gh_client
    issues = c.get(
        f"/github/repos/{gh_org}/codebase/issues", headers=gh_admin_h, params={"state": "all"}
    ).json()
    assert issues == []  # 'codebase' has only file docs, no issues/PRs
    pulls = c.get(
        f"/github/repos/{gh_org}/codebase/pulls", headers=gh_admin_h, params={"state": "all"}
    ).json()
    assert pulls == []


def test_github_a_file_body_is_searchable_as_code_and_not_as_an_issue(
    gh_client, gh_admin_h, gh_org
):
    """A string only a file's body holds is reachable through `/search/code` and absent from
    `/search/issues`.

    Real GitHub's issue search does not return files, and the index issue search builds here holds
    none (see :func:`backlot.store.github_issue_search`).
    """
    c, _ = gh_client
    # 'helper' appears only in codebase/src/pkg/utils.py's content
    issues = c.get("/github/search/issues", headers=gh_admin_h, params={"q": "helper"}).json()
    assert issues["total_count"] == 0
    assert issues["items"] == []

    body = c.get("/github/search/code", headers=gh_admin_h, params={"q": "helper"}).json()
    assert body["total_count"] == 1
    assert body["incomplete_results"] is False
    item = body["items"][0]
    assert (item["repository"]["name"], item["path"]) == ("codebase", "src/pkg/utils.py")
    assert item["name"] == "utils.py"
    assert item["sha"] == hashlib.sha1(b"def helper():\n    return 2\n").hexdigest()
    assert item["score"] == 1.0  # real reports a flat 1.0; the ORDER carries the relevance
    assert item["repository"]["full_name"] == f"{gh_org}/codebase"
    assert item["html_url"] == f"https://github.com/{gh_org}/codebase/blob/main/src/pkg/utils.py"
    # the links the item carries are ones Backlot serves
    for url in (item["url"], item["git_url"]):
        assert c.get(url.split("testserver", 1)[1], headers=gh_admin_h).status_code == 200

    # the owner-qualified `repo:` a real client sends, and a foreign owner
    def total(q):
        return c.get("/github/search/code", headers=gh_admin_h, params={"q": q}).json()[
            "total_count"
        ]

    assert total(f"repo:{gh_org}/codebase helper") == 1
    assert total("repo:other-org/codebase helper") == 0


def test_github_code_search_returns_only_a_paths_head_snapshot(gh_client, gh_admin_h):
    """Real code search indexes the DEFAULT BRANCH, so a path is one result however many snapshots
    the corpus holds — and a string surviving only in a superseded snapshot is not findable.
    """
    c, _ = gh_client

    def paths(q):
        body = c.get("/github/search/code", headers=gh_admin_h, params={"q": q}).json()
        return [(i["repository"]["name"], i["path"]) for i in body["items"]]

    # svc/rate.py is stored three times; 'LIMIT' matches all three rows and is ONE result
    assert paths("repo:history-repo LIMIT") == [("history-repo", "svc/rate.py")]
    # 'second' is HEAD's README body; 'first' only the superseded pr-1 snapshot's
    assert paths("second") == [("history-repo", "README.md")]
    assert paths("first") == []

    # the item's own url fetches the bytes that were searched
    item = c.get(
        "/github/search/code", headers=gh_admin_h, params={"q": "repo:history-repo LIMIT"}
    ).json()["items"][0]
    raw = c.get(
        item["url"].split("testserver", 1)[1],
        headers={**gh_admin_h, "Accept": "application/vnd.github.raw"},
    )
    assert raw.text == "LIMIT = 3\n"


_CODE_SEARCH_QUALIFIERS = {
    # free text with no `in:` searches the content AND the path, as real does
    "helper": [("codebase", "src/pkg/utils.py")],
    "in:file helper": [("codebase", "src/pkg/utils.py")],
    "in:path helper": [],
    "in:path svc": [("history-repo", "svc/other.py"), ("history-repo", "svc/rate.py")],
    # quoting groups a term; the quotes are not part of what is matched
    'in:path "svc/other"': [("history-repo", "svc/other.py")],
    "repo:codebase in:path src": [("codebase", "src/main.py"), ("codebase", "src/pkg/utils.py")],
    "filename:utils": [("codebase", "src/pkg/utils.py")],
    "filename:utils.py": [("codebase", "src/pkg/utils.py")],
    "path:src/pkg": [("codebase", "src/pkg/utils.py")],
    # `path:/` is real's spelling for the ROOT, not for "any path"
    "path:/": [
        ("codebase", "README.md"),
        ("diffable", "README.md"),
        ("diffable", "app.py"),
        ("history-repo", "README.md"),
        ("stated-repo", "main.py"),
    ],
    "path:pkg": [
        ("codebase", "src/pkg/utils.py"),
        ("diffable", "pkg/conf.toml"),
        ("diffable", "pkg/core.py"),
        ("diffable", "pkg/no_newline.cfg"),
    ],
    "extension:toml": [("diffable", "pkg/conf.toml")],
    "extension:.toml": [("diffable", "pkg/conf.toml")],
    # The code-search grammar in :func:`backlot.routers.github.search_code`.
    "repo:codebase def -path:pkg": [("codebase", "src/main.py")],
    "-path:pkg\trepo:codebase def": [("codebase", "src/main.py")],
    "repo:codebase def -filename:main.py": [("codebase", "src/pkg/utils.py")],
    "repo:diffable path:pkg -extension:py": [
        ("diffable", "pkg/conf.toml"),
        ("diffable", "pkg/no_newline.cfg"),
    ],
    "helper PATH:pkg": [],
    "helper EXTENSION:py": [],
    "helper\tpath:pkg": [("codebase", "src/pkg/utils.py")],
    "helper\npath:pkg": [],
    "helper\vpath:pkg": [],
    "helper\fpath:pkg": [],
    "helper\rpath:pkg": [],
    "def helper": [("codebase", "src/pkg/utils.py")],
    "def\nhelper": [],
    "path:pkg\nhelper": [],
    "path:pkg\x1chelper": [],
    "path:pkg\xa0helper": [],
    "helper)": [],
    # a trailing mark is part of its term, as `)` is: the corpus holds `helper(` and not `helper,`,
    # `helper.` or `helper:`, and its `API.` answers `api.` because the mark matches in any case
    "helper,": [],
    "helper.": [],
    "helper(": [("codebase", "src/pkg/utils.py")],
    "helper:": [],
    "source,": [("codebase", "README.md")],
    "api.": [("codebase", "README.md")],
    "key:": [("codebase", "config/secret.yaml")],
    "repo:no-such-repo helper": [],
    # a path fragment is a LITERAL: SQL LIKE's own wildcards are not a search syntax, so `_`
    # finds the one path holding an underscore rather than standing in for any character
    "in:path %": [],
    "in:path _": [("diffable", "pkg/no_newline.cfg")],
    "in:path no_newline": [("diffable", "pkg/no_newline.cfg")],
}


def test_github_code_search_qualifiers(gh_client, gh_admin_h, monkeypatch):
    from backlot.routers import github as gh

    # one `code_search` call per entry, past real's 10-a-minute cap: this checks the qualifiers
    monkeypatch.setattr(gh.get_settings(), "github_enforce_rate_limits", False)
    c, _ = gh_client
    answered = {}
    for q in _CODE_SEARCH_QUALIFIERS:
        body = c.get("/github/search/code", headers=gh_admin_h, params={"q": q}).json()
        hits = sorted((i["repository"]["name"], i["path"]) for i in body["items"])
        answered[q] = (hits, body["total_count"])
    assert answered == {
        q: (sorted(expected), len(expected)) for q, expected in _CODE_SEARCH_QUALIFIERS.items()
    }


def test_github_code_search_is_acl_scoped(gh_client, gh_admin_h, gh_user_tokens):
    """A restricted file's body is not searchable by a caller who cannot read the file.

    The same corpus test_github_file_acl_scoped uses: codebase/config/secret.yaml is people-only.
    Search is the widest door onto a body, so it has to be the same door.
    """
    c, _ = gh_client
    member_h = {"Authorization": f"Bearer {gh_user_tokens['hana@acme.com']}"}  # in 'people'
    nonmember_h = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}  # not in 'people'

    def paths(headers, q="shh"):
        body = c.get("/github/search/code", headers=headers, params={"q": q}).json()
        return [i["path"] for i in body["items"]]

    assert paths(gh_admin_h) == ["config/secret.yaml"]
    assert paths(member_h) == ["config/secret.yaml"]
    assert paths(nonmember_h) == []
    # a qualifier-only listing is the same door, not a way around it
    assert paths(nonmember_h, "extension:yaml") == []
    assert paths(member_h, "extension:yaml") == ["config/secret.yaml"]


def test_github_code_search_text_matches_only_under_the_media_type(gh_client, gh_admin_h):
    """`text_matches` is what makes a hit useful rather than merely located, and real serves it only
    when `Accept` asks for it."""
    c, _ = gh_client
    plain = c.get("/github/search/code", headers=gh_admin_h, params={"q": "helper"}).json()
    assert "text_matches" not in plain["items"][0]
    # the name read as spelt, and a `q=0` that leaves text matches in (see `_accept_types`)
    for accept, matched in (
        ("application/vnd.github.TEXT-MATCH+json", False),
        ("application/vnd.github.text-match+json;q=0", True),
        ("*/*;q=0.9, application/vnd.github.text-match+json;q=0.5", True),
    ):
        h = {**gh_admin_h, "Accept": accept}
        hit = c.get("/github/search/code", headers=h, params={"q": "helper"}).json()["items"][0]
        assert ("text_matches" in hit) is matched, accept

    h = {**gh_admin_h, "Accept": "application/vnd.github.text-match+json"}
    item = c.get("/github/search/code", headers=h, params={"q": "helper"}).json()["items"][0]
    (tm,) = item["text_matches"]
    assert tm["object_type"] == "FileContent"
    assert tm["property"] == "content"
    assert tm["object_url"] == item["url"]
    assert "def helper():" in tm["fragment"]
    (m,) = tm["matches"]
    start, end = m["indices"]
    assert tm["fragment"][start:end] == m["text"] == "helper"

    # a term repeated in the query is one occurrence in the file, so it is one match
    twice = c.get("/github/search/code", headers=h, params={"q": "helper helper"}).json()
    assert twice["items"][0]["text_matches"][0]["matches"] == [m]

    # a quoted phrase is ONE term spanning the space, not two terms carrying a stray quote
    quoted = c.get("/github/search/code", headers=h, params={"q": '"def helper"'}).json()
    (phrase,) = quoted["items"][0]["text_matches"][0]["matches"]
    assert phrase == {"text": "def helper", "indices": [0, 10]}

    # a hit matched on its PATH still carries the fragment real sends, with no match inside it
    only_path = c.get("/github/search/code", headers=h, params={"q": "in:path svc/other"}).json()
    (tm,) = only_path["items"][0]["text_matches"]
    assert tm["fragment"] == "OTHER = 0\n"
    assert tm["matches"] == []


_SEARCH_MISSING_Q = {
    "message": "Validation Failed",
    "documentation_url": "https://docs.github.com/v3/search",
    "errors": [{"resource": "Search", "field": "q", "code": "missing"}],
    "status": "422",
}
_CODE_SEARCH_PARSE_FATAL = {
    "message": "ERROR_TYPE_QUERY_PARSING_FATAL unable to parse query!",
    "documentation_url": "https://docs.github.com/rest/search/search#search-code",
    "status": "422",
}
_CODE_SEARCH_MISSING_FIELD_Q = "Failed to deserialize query string: missing field `q`"

# See :func:`backlot.routers.github.search_code` and
# :func:`backlot.pagination.github_code_search_query_refusal` for the measurement.
_CODE_SEARCH_Q_ANSWERS = {
    "": (400, "text/plain; charset=utf-8", _CODE_SEARCH_MISSING_FIELD_Q),
    "?q=": (422, _SEARCH_MISSING_Q),
    "?q=+": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=++": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=+++": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=%09": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=%09%09": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=+%09": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=%22helper": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=(helper": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=(helper)": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=helper+(path:pkg": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=--helper": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=helper+--path:pkg": (422, _CODE_SEARCH_PARSE_FATAL),
    "?q=%0A": (200, 16),
    "?q=+%0A": (200, 16),
    "?q=%0A+": (200, 16),
    "?q=%0A%0A": (200, 4),
    "?q=%0B": (200, 0),
    "?q=%0C": (200, 0),
    "?q=%0D": (200, 0),
    "?q=%1C": (200, 0),
    "?q=%1D": (200, 0),
    "?q=%1E": (200, 0),
    "?q=%1F": (200, 0),
    "?q=%C2%85": (200, 0),
    "?q=%C2%A0": (200, 0),
    "?q=%E2%80%83": (200, 0),
    "?q=%E2%80%A8": (200, 0),
    "?q=%E3%80%80": (200, 0),
}

# See :func:`backlot.routers.github.search_issues` for the measurement.
_ISSUE_SEARCH_Q_ANSWERS = {
    "": (422, _SEARCH_MISSING_Q),
    "?q=": (422, _SEARCH_MISSING_Q),
    "?q=+++": (422, _SEARCH_MISSING_Q),
    "?q=+": (422, _SEARCH_MISSING_Q),
    "?q=%09": (422, _SEARCH_MISSING_Q),
    "?q=%0A": (422, _SEARCH_MISSING_Q),
    "?q=%0B": (422, _SEARCH_MISSING_Q),
    "?q=%0C": (422, _SEARCH_MISSING_Q),
    "?q=%0D": (422, _SEARCH_MISSING_Q),
    "?q=%C2%85": (422, _SEARCH_MISSING_Q),
    "?q=%C2%A0": (422, _SEARCH_MISSING_Q),
    "?q=%E2%80%80": (422, _SEARCH_MISSING_Q),
    "?q=%E3%80%80": (422, _SEARCH_MISSING_Q),
    "?q=%1C": (200, 0),
    "?q=%1D": (200, 0),
    "?q=%1E": (200, 0),
    "?q=%1F": (200, 0),
    "?q=%E2%80%8B": (200, 0),
    "?q=%1C+is:issue": (200, 0),
    "?q=%1D+is:issue": (200, 0),
    "?q=%1E+is:issue": (200, 0),
    "?q=%1F+is:issue": (200, 0),
    "?q=is:issue+%1C": (200, 0),
    "?q=is:issue%1C": (200, 0),
}


def test_github_code_search_missing_blank_or_malformed_q(gh_client, gh_admin_h, monkeypatch):
    """A missing, blank or malformed `q`, each answered as
    :func:`backlot.routers.github.search_code` records real answering it."""
    from backlot.routers import github as gh

    # One call per query, past the 10-a-minute cap.
    monkeypatch.setattr(gh.get_settings(), "github_enforce_rate_limits", False)
    c, _ = gh_client
    answered = {}
    for qs in _CODE_SEARCH_Q_ANSWERS:
        r = c.get(f"/github/search/code{qs}", headers=gh_admin_h)
        if r.status_code == 400:
            answered[qs] = (400, r.headers["content-type"], r.text)
        elif r.status_code == 422:
            answered[qs] = (422, r.json())
        else:
            answered[qs] = (r.status_code, r.json()["total_count"])
    assert answered == _CODE_SEARCH_Q_ANSWERS


def test_github_code_search_counts_and_filters_beyond_ten_thousand_files(tmp_path):
    """The long file ranks last for needle and sorts last by path."""
    target = "zz/needle.rs"
    records = [
        {
            "source_type": "github",
            "doc_id": f"file-{i}",
            "repo": "big",
            "subtype": "file",
            "path": f"src/needle{i}.py" if i < 10_000 else target,
            "content": "needle" if i < 10_000 else "needle " + "hay " * 500,
            "author_email": "owner@x.com",
            "visibility": "public",
        }
        for i in range(10_001)
    ]
    queries = {
        "needle": 10_001,
        "needle path:zz": 1,
        "needle filename:needle.rs": 1,
        "needle extension:rs": 1,
        "needle in:file": 10_001,
        "needle in:file extension:rs": 1,
        "needle in:path extension:rs": 1,
        "needle in:file,path extension:rs": 1,
        "extension:rs": 1,
    }
    with corpus_client(tmp_path, records) as (client, settings):
        headers = {"Authorization": f"Bearer {settings.admin_token}"}
        answers = {}
        for q in queries:
            response = client.get(
                "/github/search/code", headers=headers, params={"q": q, "per_page": 1}
            )
            body = response.json()
            answers[q] = (
                body["total_count"],
                len(body["items"]),
                any(item["path"] == target for item in body["items"]),
            )
    assert answers == {q: (count, 1, count == 1) for q, count in queries.items()}


def test_github_code_search_finds_a_separator_as_text(tmp_path):
    """Stated in a corpus of its own, since the bundled ones hold no file with a separator
    U+001C-U+001F in it. :func:`backlot.routers.github.search_code` records the measurement."""
    sep = chr(0x1D)
    files = {
        "notes.md": f"before{sep}after\n",
        "main.py": f"A = '{sep}'\n",
        "plain.md": "before after\n",
    }
    records = [
        {
            "source_type": "github",
            "doc_id": f"gh-sep-{i}",
            "repo": "seps",
            "subtype": "file",
            "path": path,
            "content": content,
            "author_email": "owner@x.com",
            "visibility": "public",
        }
        for i, (path, content) in enumerate(files.items())
    ]
    answers = {
        "%1D": ["main.py", "notes.md"],
        "%1D+extension:md": ["notes.md"],
        "%1D+extension:py": ["main.py"],
        "before%1Dafter": ["notes.md"],
        "%1C+extension:md": [],
    }
    with corpus_client(tmp_path, records) as (c, settings):
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        answered = {}
        for qs in answers:
            body = c.get(f"/github/search/code?q={qs}", headers=h).json()
            answered[qs] = sorted(i["path"] for i in body["items"])
    assert answered == answers


def test_github_issue_search_refuses_a_query_less_search(gh_client, gh_admin_h):
    """A missing or empty `q`, the `q`s of whitespace or U+200B, and a separator U+001C-U+001F
    beside a qualifier, each answered as :func:`backlot.routers.github.search_issues` records
    real answering it."""
    c, _ = gh_client
    answered = {}
    for qs in _ISSUE_SEARCH_Q_ANSWERS:
        r = c.get(f"/github/search/issues{qs}", headers=gh_admin_h)
        if r.status_code == 422:
            answered[qs] = (422, r.json())
        else:
            body = r.json()
            answered[qs] = (r.status_code, body.get("total_count"))
    assert answered == _ISSUE_SEARCH_Q_ANSWERS
    # a real query still answers
    assert (
        c.get("/github/search/issues", headers=gh_admin_h, params={"q": "is:issue"}).status_code
        == 200
    )


# An issue search's `q`, and the `total_count` it answers over the `gh_client` corpus: 11 issues
# and pull requests, of them 2 issues, 1 pull request merged and closed, 2 labelled `bug`, one of
# those also `gateway`, 5 by bob, and 10 holding the word `the`, one of those labelled `bug`.
_ISSUE_SEARCH_QUALIFIERS = {
    "is:issue": 2,
    "is:merged": 1,
    "label:bug": 2,
    "author:bob": 5,
    "state:closed": 1,
    "state:open": 10,
    # a state is matched as written, and an `is:` or `type:` value in any case
    "state:CLOSED": 0,
    "state:Open": 0,
    "is:CLOSED": 1,
    "type:ISSUE": 2,
    # a qualifier follows a space, a tab, LF, CR, FF or VT, and nothing else
    "the": 10,
    "the label:bug": 1,
    "the -label:bug": 9,
    "the\t-label:bug": 9,
    "the\n-label:bug": 9,
    "the\r-label:bug": 9,
    "the\f-label:bug": 9,
    "the\v-label:bug": 9,
    "the \x1clabel:bug": 0,
    "the \x1c-label:bug": 0,
    "the \xa0-label:bug": 0,
    "the\xa0-label:bug": 0,
    # a `"` nothing closes is dropped, and a qualifier is read after a quoted run and not inside one
    'the "label:bug': 1,
    'the "-label:bug': 9,
    '"the label:bug': 1,
    '"the"label:bug': 1,
    'the "label:bug"': 0,
    'the "-label:bug"': 0,
    '"the label:bug"': 0,
    'the"label:bug': 0,
    # a negated label, author, state or `is:merged` leaves out what the qualifier keeps
    "-label:bug": 9,
    "-label:BUG": 9,
    "label:bug -label:gateway": 1,
    "-author:bob": 6,
    "-author:BOB": 6,
    "-state:closed": 10,
    "-is:merged": 10,
    "-is:MERGED": 10,
    "is:pr -is:merged": 8,
    # a negated state is matched as written
    "-state:CLOSED": 11,
    "state:closed -state:CLOSED": 1,
    # and the same qualifier with the same value beside it is dropped
    "label:bug -label:bug": 9,
    "-label:BUG label:bug": 9,
    "author:bob -author:BOB": 6,
    "is:merged -is:merged": 10,
    "state:closed -state:closed": 10,
    # a negated `is:` outside `merged`, `unmerged` and `draft`, `type:` and `in:` are not applied
    "-is:pr": 11,
    "is:issue -is:pr": 2,
    "is:issue -is:issue": 2,
    "-is:open": 11,
    "-type:issue": 11,
    "-in:title": 11,
    # a key is read as written, and in another case it is free text, which finds nothing here
    "IS:issue": 0,
    "Is:issue": 0,
    "LABEL:bug": 0,
    "Label:bug": 0,
    "-LABEL:bug": 0,
    "STATE:closed": 0,
    "AUTHOR:bob": 0,
    "IN:title": 0,
    "TYPE:pr": 0,
    "REPO:gateway": 0,
    # a value runs on to the next space, and the end of `q` is stripped of the whitespace a
    # qualifier may follow
    **{f"label:bug{c}the": 0 for c in "\t\n\v\f\r\x1c\x1f\x85\xa0\u2000\u2028\u3000"},
    "label:bug\t the": 0,
    'label:"bug"\tthe': 1,
    "label:bug\tis:closed": 0,
    "-label:bug\tthe": 11,
    **{f"label:bug{c}": 2 for c in "\t\n\v\f\r"},
    "label:bug\t ": 2,
    **{f"label:bug{c}": 0 for c in "\x1c\x1f\x85\xa0\u2000\u2028\u3000"},
    # 10 rows are in public repositories and 1, an issue, in a private one; every row is unlocked
    # and no pull a draft, and a value outside these keeps nothing
    "is:unmerged": 8,
    "is:UNMERGED": 8,
    "is:issue is:unmerged": 0,
    "is:draft": 0,
    "is:locked": 0,
    "is:unlocked": 11,
    "is:UNLOCKED": 11,
    "is:public": 10,
    "is:PUBLIC": 10,
    "is:private": 1,
    "is:PRIVATE": 1,
    "is:pr is:private": 0,
    "is:bogus": 0,
    "is:issue is:bogus": 0,
    "type:PR": 9,
    "type:open": 0,
    "type:merged": 0,
    "type:public": 0,
    "type:bogus": 0,
    # a negated `is:draft` keeps every pull and no issue, a negated `is:unmerged` leaves out what
    # `is:unmerged` keeps, and each drops the same qualifier beside it
    "-is:draft": 9,
    "-is:DRAFT": 9,
    "is:draft -is:draft": 9,
    "is:issue -is:draft": 0,
    "-is:unmerged": 3,
    "is:unmerged -is:unmerged": 3,
    "-is:unlocked": 11,
    "-is:locked": 11,
    "-is:private": 11,
    "-is:public": 11,
    "-is:bogus": 11,
    "-type:open": 11,
    "-type:merged": 11,
    "-type:bogus": 11,
}


def test_github_issue_search_reads_a_qualifier_as_real_does(
    gh_client, gh_admin_h, gh_user_tokens, monkeypatch
):
    """Each `q` answered as :func:`backlot.routers.github._issue_negations`,
    :func:`backlot.routers.github._issue_qual_match` and
    :func:`backlot.routers.github.search_issues` record real answering it beside
    `repo:psf/requests`."""
    from backlot.routers import github as gh

    # one search per entry, past real's 30-a-minute cap
    monkeypatch.setattr(gh.get_settings(), "github_enforce_rate_limits", False)
    c, _ = gh_client
    answered = {}
    for q in _ISSUE_SEARCH_QUALIFIERS:
        r = c.get("/github/search/issues", headers=gh_admin_h, params={"q": q})
        answered[q] = r.json()["total_count"]
    assert answered == _ISSUE_SEARCH_QUALIFIERS
    # `is:private` keeps only private repositories the caller is allowed to see
    bob = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}
    hana = {"Authorization": f"Bearer {gh_user_tokens['hana@acme.com']}"}
    assert (
        c.get("/github/search/issues", headers=bob, params={"q": "is:private"}).json()[
            "total_count"
        ]
        == 0
    )
    assert (
        c.get("/github/search/issues", headers=hana, params={"q": "is:private"}).json()[
            "total_count"
        ]
        == 1
    )


def _not_a_date(value):
    return (
        f'"{value}" is not a recognized date/time format. Please provide an ISO 8601 date/time '
        "value, such as YYYY-MM-DD."
    )


def _not_a_number(value):
    return f'"{value}" is not a numeric value - please provide an integer value'


_NO_SUCH_USERS = (
    "The listed users cannot be searched either because the users do not exist or you do not have "
    "permission to view the users."
)
_NO_SUCH_PROJECT = "An invalid project was specified."
_NO_SUCH_STATUS = "Unknown issue status. Use an exact status name or category key."
_NO_SUCH_LINK = "Unsupported type for the closing reference filter."
# An issue search's `q`, and the numbers it finds or the `message` of its 422, over the four rows of
# the test below. Number 4 is private to its author.
_ISSUE_SEARCH_VALUES = {
    "created:2026-01-01": [1, 2],
    "created:>2026-01-01": [3, 4],
    "created:2026-01-01..2026-01-02": [1, 2, 3],
    "created:2026-01-01T23:59:59Z": [2],
    "created:>2026-01-02T08:59:59+09:00": [3, 4],
    "created:>2026-01-01 created:2026-01-01..2026-01-02": [3],
    "updated:>2026-02-28": [1],
    "closed:>2000-01-01": [2, 4],
    "closed:2026-02-01": [2],
    "comments:>=0": [1, 2, 3, 4],
    "comments:>1": [2, 4],
    "comments:>=2": [2, 4],
    "comments:0": [1],
    # the line comment on the pull is not one of the `comments` its item counts
    "comments:1": [3],
    "created:2026": [1, 2, 3, 4],
    "created:2025": [],
    "created:2026-01": [1, 2, 3, 4],
    "updated:<2026-03": [2, 3, 4],
    "updated:>2026-02": [1],
    "created:<2026-01-02": [1, 2],
    "created:<=2026-01-02": [1, 2, 3],
    "created:>=2026-01-02": [3, 4],
    "created:2026-01-02..*": [3, 4],
    "created:*..2026-01-02": [1, 2, 3],
    "comments:<2": [1, 3],
    "comments:<=2": [1, 2, 3],
    "comments:0..1": [1, 3],
    "comments:2..*": [2, 4],
    "comments:*..2": [1, 2, 3],
    "assignee:ava": [2],
    "assignee:BOB": [2, 3],
    "assignee:*": [2, 3, 4],
    "assignee:ava assignee:bob": [2],
    "assignee:dan": [],
    "milestone:v1": [2],
    "milestone:V1": [2],
    'milestone:"next one"': [3],
    "milestone:nope": [],
    "no:assignee": [1],
    "no:label": [2, 4],
    "no:Label": [2, 4],
    "no:milestone": [1],
    "no:bogus": [1, 2, 3, 4],
    # the others that narrow nothing
    "archived:false": [1, 2, 3, 4],
    "archived:bogus": [1, 2, 3, 4],
    "language:python": [1, 2, 3, 4],
    "sort:updated": [1, 2, 3, 4],
    "sort:bogus": [1, 2, 3, 4],
    "has:label": [1, 2, 3, 4],
    "has:bogus": [1, 2, 3, 4],
    # beside free text and the qualifiers read before
    "pool created:>2026-01-01": [3, 4],
    "pool is:issue closed:>2000-01-01 no:label sort:updated": [2, 4],
    # what is not read stays free text
    "created:20260101": [],
    "created:=2026-01-01": [],
    "created:2026-01-01..": [],
    "-created:20260101": [1, 2, 3, 4],
    "created:>20260101": [1, 2, 3, 4],
    "created:<20260101": [],
    "created:2025-01-01..20260101": [],
    "created:>260101": [1, 2, 3, 4],
    "created:>26001": [1, 2, 3, 4],
    "-created:=2026-01-01": [],
    "-created:2026-01-01..": [],
    "-archived:false": [],
    "-language:python": [],
    # negated value qualifiers keep what the plain form leaves out; `-no:`, `-has:` and `-sort:`
    # narrow nothing
    "-created:2026-01-01": [3, 4],
    "-created:>2026-01-01": [1, 2],
    "-created:2026-01-01..2026-01-02": [4],
    "-updated:>2026-02-28": [2, 3, 4],
    "-closed:>2000-01-01": [1, 3],
    "-comments:>1": [1, 3],
    "-comments:1": [1, 2, 4],
    "-assignee:ava": [1, 3, 4],
    "-assignee:*": [1],
    "-assignee:ava -assignee:bob": [1, 4],
    "-milestone:v1": [1, 3, 4],
    "-milestone:V1": [1, 3, 4],
    '-milestone:"next one"': [1, 2, 4],
    "-milestone:nope": [1, 2, 3, 4],
    "-created:>2026-01-01 -comments:>1": [1],
    "-no:assignee": [1, 2, 3, 4],
    "-no:label": [1, 2, 3, 4],
    "-no:milestone": [1, 2, 3, 4],
    "-no:bogus": [1, 2, 3, 4],
    "-has:label": [1, 2, 3, 4],
    "-sort:updated": [1, 2, 3, 4],
    # with no value
    "-milestone:": [1, 2, 3, 4],
    "no:": [1, 2, 3, 4],
    "-no:": [1, 2, 3, 4],
    "has:": [1, 2, 3, 4],
    "-has:": [1, 2, 3, 4],
    "sort:": [1, 2, 3, 4],
    "-sort:": [1, 2, 3, 4],
    "archived:": [1, 2, 3, 4],
    "language:": [1, 2, 3, 4],
    "milestone:": [],
    "merged:>2020-01-01": [],
    "reactions:>0": [],
    "commenter:ava": [],
    "team:{org}/eng": [],
    "status:success": [],
    "linked:pr": [],
    "assignee:@me": [],
    "author:@me": [],
    # a value real refuses
    "created:bogus": _not_a_date("bogus"),
    "updated:bogus": _not_a_date("bogus"),
    "closed:bogus": _not_a_date("bogus"),
    "merged:bogus": _not_a_date("bogus"),
    "created:>bogus": _not_a_date("bogus"),
    "-created:bogus": _not_a_date("bogus"),
    "created:2020-13-01": _not_a_date("2020-13-01"),
    "created:*": _not_a_date("*"),
    "created:bogus..2026-01-02": _not_a_date("bogus"),
    "created:2026-01-01..bogus": _not_a_date("bogus"),
    "created:2026-13": _not_a_date("2026-13"),
    "created:2026-W01-4": _not_a_date("2026-W01-4"),
    "comments:=1": _not_a_number("=1"),
    "comments:1..abc": _not_a_number("abc"),
    "comments:*": _not_a_number("*"),
    "created:": _not_a_date(""),
    "created: pool": _not_a_date(""),
    "-created:20261301": _not_a_date("20261301"),
    "created:>26366": _not_a_date("26366"),
    "created:2026001": _not_a_date("2026001"),
    "created:>1577836800": _not_a_date("1577836800"),
    "comments:abc": _not_a_number("abc"),
    "-comments:abc": _not_a_number("abc"),
    "reactions:abc": _not_a_number("abc"),
    "-reactions:abc": _not_a_number("abc"),
    "interactions:abc": _not_a_number("abc"),
    "-interactions:abc": _not_a_number("abc"),
    "comments:": _not_a_number(""),
    "-comments:": _not_a_number(""),
    "author:nosuchuser": _NO_SUCH_USERS,
    "-author:nosuchuser": _NO_SUCH_USERS,
    "assignee:nosuchuser": _NO_SUCH_USERS,
    "-assignee:nosuchuser": _NO_SUCH_USERS,
    "commenter:nosuchuser": _NO_SUCH_USERS,
    "-commenter:nosuchuser": _NO_SUCH_USERS,
    "author:": _NO_SUCH_USERS,
    "-author:": _NO_SUCH_USERS,
    "assignee:": _NO_SUCH_USERS,
    "-assignee:": _NO_SUCH_USERS,
    "commenter:": _NO_SUCH_USERS,
    "-commenter:": _NO_SUCH_USERS,
    "team:{org}/core": '"{org}/core" is not a valid team name.',
    "team:bogus": '"bogus" is not a valid team name.',
    "project:{org}/1": _NO_SUCH_PROJECT,
    "project:bogus": _NO_SUCH_PROJECT,
    "status:bogus": _NO_SUCH_STATUS,
    "linked:bogus": _NO_SUCH_LINK,
}


@pytest.mark.parametrize("admin", [True, False])
def test_github_issue_search_reads_a_qualifiers_value(tmp_path, admin, monkeypatch):
    """Each `q` answered as :func:`backlot.routers.github._issue_value_tests` and
    :func:`backlot.routers.github._issue_value_refusal` record real answering it. Only the private
    row names cleo, so to a caller who cannot read it nobody has that login."""
    from backlot.routers import github as gh

    said = {"author_email": "ava@acme.com", "content": "seen"}
    line_comment = {**said, "path": "a.py", "line": 1}

    def record(n, created, comments, **stated):
        return {
            "source_type": "github",
            "doc_id": f"i{n}",
            "repo": "app",
            "group": "eng",
            "number": n,
            "title": "Pool",
            "content": "Size",
            "author_email": "ava@acme.com",
            "visibility": "public",
            "created": created,
            "state": "open",
            "comments": comments,
            **stated,
        }

    records = [
        record(1, "2026-01-01T00:00:00Z", [], updated="2026-03-01T00:00:00Z", labels=["bug"]),
        record(
            2,
            "2026-01-01T23:59:59Z",
            [said, said],
            state="closed",
            closed_at="2026-02-01T12:00:00Z",
            assignees=["ava@acme.com", "bob@acme.com"],
            milestone="v1",
        ),
        record(
            3,
            "2026-01-02T00:00:00Z",
            [said, line_comment],
            subtype="pull_request",
            author_email="dan@acme.com",
            assignees=["bob@acme.com"],
            milestone="next one",
            labels=["bug"],
        ),
        record(
            4,
            "2026-01-03T00:00:00Z",
            [said, said, said],
            visibility="private",
            state="closed",
            assignees=["cleo@acme.com"],
            milestone="secret",
        ),
        record(
            5, "2026-01-03T00:00:00Z", [], subtype="file", path="a.py", author_email="bob@acme.com"
        ),
    ]
    with corpus_client(tmp_path, records) as (c, settings):
        # one search per entry, past real's 30-a-minute cap
        monkeypatch.setattr(gh.get_settings(), "github_enforce_rate_limits", False)
        tokens = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        token = settings.admin_token if admin else tok(tokens, "bob@acme.com")
        org = c.get("/_meta/users").json()["org"]
        expected = {
            q.replace("{org}", org): want.replace("{org}", org)
            if isinstance(want, str)
            else [n for n in want if admin or n != 4]
            for q, want in _ISSUE_SEARCH_VALUES.items()
        }
        expected["assignee:cleo"] = [4] if admin else _NO_SUCH_USERS
        expected["-assignee:cleo"] = [1, 2, 3] if admin else _NO_SUCH_USERS
        expected["milestone:secret"] = [4] if admin else []
        expected["-milestone:secret"] = [1, 2, 3]
        answered, refusals = {}, []
        for q in expected:
            r = c.get(
                "/github/search/issues",
                headers={"Authorization": f"Bearer {token}"},
                params={"q": q},
            )
            body = r.json()
            if r.status_code == 422:
                answered[q] = body["errors"][0]["message"]
                refusals.append(body)
            else:
                answered[q] = sorted(i["number"] for i in body["items"])
                assert body["total_count"] == len(body["items"]), q
    assert answered == expected
    assert refusals == [
        {
            "message": "Validation Failed",
            "errors": [{"message": message, "resource": "Search", "field": "q", "code": "invalid"}],
            "documentation_url": "https://docs.github.com/v3/search/",
            "status": "422",
        }
        for message in expected.values()
        if isinstance(message, str)
    ]


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("indexed", [True, False])
def test_github_issue_search_fields(tmp_path, admin, indexed, monkeypatch):
    """See :func:`backlot.routers.github._issue_groups`. The two words of a joined
    term can be far apart in one field, even in separate comments on the same issue."""
    from backlot.routers import github as gh

    if not indexed:
        monkeypatch.setattr(store, "_has_fts", lambda conn, source: False)
    rows = [
        ("timeout", "the connection drops", []),
        ("no title", "a timeout on a connection", []),
        ("timeout ÉTÉ", "no body", []),
        ("no title", "no body", ["a timeout"]),
        ("no title", "no body", ["timeout", "connections"]),
        ("connection", "no body", ["timeout"]),
    ]
    records = [
        {
            "source_type": "github",
            "doc_id": f"i{n}",
            "repo": "app",
            "number": n,
            "title": title,
            "content": body,
            "author_email": "ava@acme.com" if n == 5 else "bob@acme.com",
            "visibility": "private" if n == 5 else "public",
            "created": "2026-10-01T09:00:00Z",
            "state": "open",
            "comments": [
                {"author_email": "ava@acme.com", "created_ts": 1790845200, "content": text}
                for text in comments
            ],
        }
        for n, (title, body, comments) in enumerate(rows, 1)
    ]
    expected = {
        "timeout": [1, 2, 3, 4, 5, 6],
        "timeout in:title": [1, 3],
        "timeout in:body": [2],
        "timeout in:comments": [4, 5, 6],
        "timeout in:title,body": [1, 2, 3],
        "timeout connection in:title,body": [1, 2],
        "timeout-connection in:title,body": [2],
        "connection-timeout in:comments": [5],
        "timeout-connection in:title": [],
        "timeout in:TITLE": [1, 3],
        "timeout in:title in:comments": [1, 3, 4, 5, 6],
        "timeout in:bogus": [1, 2, 3, 4, 5, 6],
        "connection timeout": [1, 2, 5, 6],
        "timeout, connection": [1, 2, 5, 6],
        "ÉTÉ": [3],
        **{f"timeout{s}connection": [1, 2, 5, 6] for s in " \t\n\r\f\v"},
        **{f"timeout{s}connection": [2, 5] for s in "-/,+;(|=&*@#!?\\~^%$<>[{`"},
        **{f"timeout{s}connection": [2, 5] for s in "\xa0\u2003\u200b\u2014\u2028\u3000\x85"},
        **{f"timeout{s}connection": [2, 5] for s in "\x1c\x1d\x1e\x1f"},
        "timeout--connection": [2, 5],
    }
    with corpus_client(tmp_path, records) as (c, settings):
        # one search per entry, past real's 30-a-minute cap
        monkeypatch.setattr(gh.get_settings(), "github_enforce_rate_limits", False)
        tokens = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        token = settings.admin_token if admin else tok(tokens, "bob@acme.com")
        answers = {}
        for q in expected:
            r = c.get(
                "/github/search/issues",
                headers={"Authorization": f"Bearer {token}"},
                params={"q": q},
            )
            result = r.json()
            answers[q] = result["total_count"], sorted(i["number"] for i in result["items"])
    visible = {q: [n for n in hits if admin or n != 5] for q, hits in expected.items()}
    assert answers == {q: (len(hits), hits) for q, hits in visible.items()}


@pytest.mark.parametrize("indexed", [True, False])
def test_github_search_review_text_follows_file_access(tmp_path, indexed, monkeypatch):
    """Alternate callers on one connection so a scoped search cannot inherit an admin's matches. See
    :func:`backlot.store.github_issue_search` for the measurement."""
    if not indexed:
        monkeypatch.setattr(store, "_has_fts", lambda conn, source: False)
    base = {
        "source_type": "github",
        "repo": "app",
        "title": "Pool",
        "content": "Size",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "created": "2026-10-01T09:00:00Z",
    }
    records = [
        dict(base, doc_id="f1", subtype="file", path="pool.py", author_email="bob@acme.com"),
        dict(base, doc_id="f2", subtype="file", path="lock.py", visibility="private"),
        dict(
            base,
            doc_id="p1",
            subtype="pull_request",
            state="open",
            number=1,
            reviews=[{"author_email": "bob@acme.com", "state": "COMMENTED", "body": "deadlock"}],
            comments=[
                {"content": text, "path": path, "line": 1, "author_email": "ava@acme.com"}
                for text, path in [
                    ("regression", "pool.py"),
                    ("starvation", "lock.py"),
                    ("absent", "gone.py"),
                ]
            ],
        ),
    ]
    with corpus_client(tmp_path, records) as (c, settings):
        tokens = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        bob = tok(tokens, "bob@acme.com")
        answers = []
        expected = []
        conn = c.app.state.conn
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            for token in (settings.admin_token, bob, settings.admin_token):
                for term in (
                    "deadlock",
                    "regression",
                    "starvation",
                    "absent",
                    "deadlock-starvation",
                ):
                    for field in ("", " in:comments", " in:title,body"):
                        q = term + field
                        result = c.get(
                            "/github/search/issues",
                            headers={"Authorization": f"Bearer {token}"},
                            params={"q": q},
                        ).json()
                        answers.append(
                            (q, result["total_count"], [i["number"] for i in result["items"]])
                        )
                        found = (
                            field != " in:title,body"
                            and term != "absent"
                            and ("starvation" not in term or token != bob)
                        )
                        expected.append((q, int(found), [1] if found else []))
        finally:
            conn.set_trace_callback(None)
        builds = [s for s in statements if s.startswith("INSERT INTO temp.issue_text(")]
        assert len(builds) == int(indexed)
        assert answers == expected


@pytest.mark.parametrize("indexed", [True, False])
def test_github_issue_search_puts_a_literal_match_first(tmp_path, indexed, monkeypatch):
    """An issue whose title spells `DOCS-210` comes before one whose title holds `docs` and `210`
    apart, and more often (see :func:`backlot.store._fts_relevance_order`)."""
    if not indexed:
        monkeypatch.setattr(store, "_has_fts", lambda conn, source: False)
    titles = ["tracked elsewhere, for now, as DOCS-210", "docs 210 docs 210"]
    records = [
        {
            "source_type": "github",
            "doc_id": f"i{n}",
            "repo": "app",
            "number": n,
            "title": title,
            "content": "no body",
            "author_email": "ava@acme.com",
            "visibility": "public",
        }
        for n, title in enumerate(titles, 1)
    ]
    with corpus_client(tmp_path, records) as (c, settings):
        h = {"Authorization": f"Bearer {settings.admin_token}"}

        def numbers(q):
            r = c.get("/github/search/issues", headers=h, params={"q": q})
            return [i["number"] for i in r.json()["items"]]

        assert numbers("DOCS-210") == [1, 2]
        assert numbers("docs 210") == [2, 1]


def test_github_errors_answer_githubs_envelope(gh_client, gh_admin_h, gh_org):
    """`{"message", "documentation_url", "status"}`, not FastAPI's `{"detail": …}`.

    PyGithub picks its exception CLASS off `message`, so `detail` cost a client the difference
    between `BadCredentialsException` and a bare `GithubException` (pinned in `tests/test_sdk.py`).
    The wording was already real's; only the shape around it was not.
    """
    c, _ = gh_client
    r = c.get(f"/github/repos/{gh_org}/no-such-repo", headers=gh_admin_h)
    assert r.status_code == 404
    assert r.json() == {
        "message": "Not Found",
        "documentation_url": "https://docs.github.com/rest/repos/repos#get-a-repository",
        "status": "404",
    }
    assert "detail" not in r.json()
    # a repo the caller cannot see answers the same as one that is not there, as it did before
    assert c.get(f"/github/repos/{gh_org}/vault", headers=gh_admin_h).status_code == 200
    # non-github paths keep FastAPI's default envelope
    assert "detail" in c.get("/no-such-route").json()


def test_github_401_says_which_credential_failed(gh_client, gh_admin_h, gh_org):
    """Two causes, two messages, as real has them (measured against api.github.com):
    a credential that arrived and did not resolve is "Bad credentials", and a request carrying none
    is "Requires authentication". A client telling "I forgot the token" from "my token is wrong"
    read one answer for both before this.

    Which `Authorization` values real reads as a credential is
    :func:`backlot.auth.github_credential`'s table; one it does not is the second case, not the
    first (see :func:`backlot.routers.github._require`).

    Both carry the bare `https://docs.github.com/rest`, which is what real answers on the routes a
    Backlot caller can meet a 401 on — a 404's route-specific anchor is not used here.
    """
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/codebase"
    missing = c.get(url)
    assert missing.status_code == 401
    assert missing.json() == {
        "message": "Requires authentication",
        "documentation_url": "https://docs.github.com/rest",
        "status": "401",
    }
    for no_credential in ("Basic Zm9vOmJhcg==", "just-a-value"):
        r = c.get(url, headers={"Authorization": no_credential})
        assert r.status_code == 401 and r.json()["message"] == "Requires authentication", (
            no_credential
        )
    for value in (
        "Bearer usr-not-a-real-token",
        "Bearer",
        "token",
        "Bearer,",
        "Basic",
        "Basic !!!!",
    ):
        bad = c.get(url, headers={"Authorization": value})
        assert bad.status_code == 401
        assert bad.json() == {
            "message": "Bad credentials",
            "documentation_url": "https://docs.github.com/rest",
            "status": "401",
        }, value
    # a bad bearer still wins over an unsupported version — see _validate_bad_credential
    bad_and_unversioned = c.get(
        url,
        headers={
            "Authorization": "Bearer usr-not-a-real-token",
            "X-GitHub-Api-Version": "1999-01-01",
        },
    )
    assert bad_and_unversioned.status_code == 401
    assert bad_and_unversioned.json()["message"] == "Bad credentials"
    # two copies of a token that resolves are a bad credential too
    twice = c.get(url, headers=[("Authorization", gh_admin_h["Authorization"])] * 2)
    assert (twice.status_code, twice.json()["message"]) == (401, "Bad credentials")
    assert c.get(url, headers=gh_admin_h).status_code == 200


def test_github_documentation_url_names_the_route_that_failed(gh_client, gh_admin_h, gh_org):
    """Real's `documentation_url` is per-ENDPOINT — `/branches` names the list-branches anchor,
    `/tags` the list-tags one — so a single root URL would be a divergence on every 404. The table
    was measured by requesting each route shape against a repository that does not exist.

    Every route the app serves needs an entry, which is what the first assertion holds: a route
    added without one would answer the root and nobody would notice.
    """
    from backlot.errors import github as gh_errors

    c, _ = gh_client
    served = {p for p in c.get("/openapi.json").json()["paths"] if p.startswith("/github")}
    assert set(gh_errors.ROUTE_DOCS) == served, (
        "routes with no documentation_url: "
        f"{sorted(served - set(gh_errors.ROUTE_DOCS))}; entries for routes that are gone: "
        f"{sorted(set(gh_errors.ROUTE_DOCS) - served)}"
    )

    missing = f"/github/repos/{gh_org}/no-such-repo"
    for path, expected in (
        (f"{missing}/branches", "rest/branches/branches#list-branches"),
        (f"{missing}/tags", "rest/repos/repos#list-repository-tags"),
        (
            f"{missing}/collaborators",
            "rest/collaborators/collaborators#list-repository-collaborators",
        ),
        (f"{missing}/issues/1", "rest/issues/issues#get-an-issue"),
        (f"{missing}/pulls/1/files", "rest/pulls/pulls#list-pull-requests-files"),
        # the two routes that take the rest of the path as one parameter still resolve
        (f"{missing}/git/ref/heads/release/2026-03", "rest/git/refs#get-a-reference"),
        (
            f"{missing}/contents/src/ingest/consumer.py",
            "rest/repos/contents#get-repository-content",
        ),
        *(
            (f"/github/rate_limit{escape}", "rest")
            for escape in ("%09", "%0D", "%0A", "%23", "%3F")
        ),
        (f"{missing}%0D", "rest/repos/repos#get-a-repository"),
    ):
        r = c.get(path, headers=gh_admin_h)
        assert r.status_code == 404, path
        assert r.json()["documentation_url"] == f"https://docs.github.com/{expected}", path


def test_github_tolerates_the_pagination_values_real_tolerates(gh_client, gh_admin_h, gh_org):
    """Real's listings refuse no pagination value. Measured on a public repository's issue listing:
    `per_page=0`, `per_page=abc`, `page=0`, `page=-1` and `page=abc` are each a 200 with the
    defaults applied, and a per_page above the cap is a 200 at the cap. (Of the ten surfaces
    measured `/search/code` is the one that refuses, and refuses in text/plain; see the code search
    tests.)

    Backlot declared `ge=1` and an `int` annotation, so FastAPI answered its 422 before
    `clamp_page` was reached and a paginator computing an edge value got a hard error where
    production absorbs it. Both are gone: the parameter absorbs a value it cannot parse, and the
    OpenAPI schema stays an integer, which is what real's own spec declares — the tolerance
    belongs in the runtime where real has it, not in the contract where real does not.
    """
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/codebase/issues"
    full = c.get(base, headers=gh_admin_h).json()
    for params in (
        {"per_page": 0},
        {"page": 0},
        {"page": -1},
        {"per_page": -5},
        {"per_page": "abc"},
        {"page": "abc"},
        {"page": ""},
    ):
        r = c.get(base, headers=gh_admin_h, params=params)
        assert r.status_code == 200, params
        assert r.json() == full, params
    # over the cap is still the cap (real's 100), not an error
    assert c.get(base, headers=gh_admin_h, params={"per_page": 100_000}).status_code == 200
    # ...and the parameter is still declared an integer, as real's spec declares it
    route = "/github/repos/{owner}/{repo}/issues"
    spec = c.get("/openapi.json").json()["paths"][route]["get"]
    page = next(p for p in spec["parameters"] if p["name"] == "page")
    assert {"type": "integer"} in page["schema"]["anyOf"]


#: GitHub's OpenAPI description, `components/parameters` `per-page` and `page`, read 2026-09-09
#: (github/rest-api-description, `descriptions/api.github.com/api.github.com.json`), verbatim.
_REAL_PAGE_PARAMETER_DESCRIPTIONS = {
    "per_page": (
        "The number of results per page (max 100). For more information, see "
        '"[Using pagination in the REST API]'
        '(https://docs.github.com/rest/using-the-rest-api/using-pagination-in-the-rest-api)."'
    ),
    "page": (
        "The page number of the results to fetch. For more information, see "
        '"[Using pagination in the REST API]'
        '(https://docs.github.com/rest/using-the-rest-api/using-pagination-in-the-rest-api)."'
    ),
}


def _schema_bounds(schema: dict) -> set[str]:
    """The upper-bound keywords a parameter schema declares, at its top level or in any `anyOf`
    branch, which is where FastAPI puts the integer half of an `int | None` parameter."""
    keys = set(schema) | set().union(*(set(branch) for branch in schema.get("anyOf", [])))
    return keys & {"maximum", "exclusiveMaximum"}


def test_github_the_spec_declares_reals_page_parameters(gh_client):
    """GitHub's OpenAPI description declares the shared `per-page` parameter as `{type: integer,
    default: 30}` and `page` as `{type: integer, default: 1}` (github/rest-api-description,
    `components/parameters`, read 2026-09-07 and again 2026-09-09), each under a description on the
    parameter itself. Sixteen of the seventeen routes served here that page reference the two; the
    seventeenth, `GET /repos/{owner}/{repo}/statuses/{sha}`, is the legacy alias the description
    names only in the prose of `/commits/{ref}/statuses`, which references them. The three routes
    whose inline `per_page` default differs — `/notifications` at 50,
    `/orgs/{org}/copilot/billing/seats` at 50 and `/organizations/{org}/settings/billing/budgets`
    at 10 — are indeed unserved here; `/zen` declares no parameters at all, so it is not in that
    set. Backlot's slice declared neither default and neither description: FastAPI writes no default
    for a parameter whose runtime default is None, and the handlers keep None to tell an unsent size
    from a sent one. The spec is what `backlot mcp` hands an agent as a tool, so a default the
    document does not state is one the agent cannot know.

    The description matters for one number: "(max 100)" is the ONLY place real states `per_page`'s
    cap. Its schema is a bare `{type: integer}` with no `maximum`, and that absence is a
    declaration, not an oversight: real serves `per_page=101` at the cap rather than refusing it
    (`test_github_pages_at_reals_thirty_and_caps_at_its_hundred`), so a schema bound would have a
    generated client refuse what the server accepts. A served document that declared `default: 30`
    with no ceiling left 500 looking legal when 500 comes back as 100. So this test holds the
    description to real's text and the schema to no bound, and it holds the 100 in the prose to the
    100 the route applies, since the text is built from that constant rather than spelled out twice.

    Both are written onto the served document after FastAPI builds it, on GitHub's operations
    alone: a Slack `page` keeps the schema its router declared by hand.
    """
    from backlot.routers import github as gh

    c, _ = gh_client
    spec = c.get("/openapi.json").json()
    seen = 0
    for path, item in spec["paths"].items():
        if not path.startswith("/github/"):
            continue
        for op in item.values():
            for p in op.get("parameters", []):
                if p["name"] in ("page", "per_page"):
                    assert p["schema"]["default"] == {"per_page": 30, "page": 1}[p["name"]], path
                    assert {"type": "integer"} in p["schema"]["anyOf"], path  # still an integer
                    assert p["description"] == _REAL_PAGE_PARAMETER_DESCRIPTIONS[p["name"]], path
                    assert not _schema_bounds(p["schema"]), path  # the cap is prose, as on real
                    seen += 1
    assert seen == 2 * 17  # the seventeen routes that page, both parameters each
    # the cap the prose states is the cap the route applies, read from the one constant
    assert f"(max {gh.PER_PAGE_MAX})" in gh.PAGE_PARAMETERS["per_page"][1]
    assert gh.PAGE_PARAMETERS["per_page"][0] == gh.PER_PAGE_DEFAULT
    slack = spec["paths"]["/slack/api/search.messages"]["get"]["parameters"]
    assert "default" not in next(p for p in slack if p["name"] == "page")["schema"]
    # ...and the MCP slice, built from the same document, carries them to an agent
    mcp = c.get("/_meta/openapi/github").json()
    code = mcp["paths"]["/github/search/code"]["get"]["parameters"]
    per_page = next(p for p in code if p["name"] == "per_page")
    assert per_page["schema"]["default"] == 30
    assert per_page["description"] == _REAL_PAGE_PARAMETER_DESCRIPTIONS["per_page"]


def test_github_pages_at_reals_thirty_and_caps_at_its_hundred(tmp_path):
    """Real serves 30 items when `per_page` is not sent and 100 for any sent size at or above it,
    on every listing and search measured. On api.github.com on 2026-09-06, `psf/requests/issues?state=all`,
    `psf/requests/tags`, `psf/requests/pulls?state=all` and `/search/issues?q=repo:psf/requests+timeout`
    each answer 30 items with no `per_page` and 100 for `per_page=100`, `101` and `500` alike;
    `/user/repos` answers 30 unsent and its full 94 for each of the three, which is under the cap.
    GitHub's OpenAPI description declares the shared `per-page` parameter "The number of results per
    page (max 100)." with `default: 30`, the two numbers measured.

    Backlot sized every GitHub page from the server's `default_page_size` (100) and `max_page_size`
    (1000), the two numbers every other router reads: a client walking a 120-issue repository without
    naming a size took two pages here and five on real, and one asking for 500 got five times real's
    page. The `Link` header already paged the way real's does (#131: an unsent size omitted, `last`
    computed from the size applied), so it described the wrong page length faithfully. The corpus is
    built here because no repository in the bundled one holds more than 30 documents.
    """
    from backlot.routers import github as gh

    issues = [
        {
            "source_type": "github",
            "doc_id": f"gh-wide-{i}",
            "repo": "wide",
            "subtype": "issue",
            "title": f"Issue {i}",
            "content": "body",
            "visibility": "public",
            "author_email": "ava@acme.com",
        }
        for i in range(120)
    ]
    files = [
        {
            "source_type": "github",
            "doc_id": f"gh-wide-file-{i}",
            "repo": "wide",
            "subtype": "file",
            "path": f"src/module_{i}.py",
            "title": f"module_{i}.py",
            "content": "print('hi')\n",
            "visibility": "public",
            "author_email": "ava@acme.com",
        }
        for i in range(120)
    ]
    settings = build_corpus(tmp_path, issues + files, name="wide.jsonl")
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        org = c.get("/_meta/users").json()["org"]
        # the issue listing pages by cursor and links `next` alone; the searches link `last`, the
        # page the size APPLIED reaches over 120 rows
        surfaces = (
            (f"/github/repos/{org}/wide/issues", {"state": "all"}, lambda b: b, "next"),
            ("/github/search/issues", {"q": f"repo:{org}/wide"}, lambda b: b["items"], "last"),
            (
                "/github/search/code",
                {"q": f"repo:{org}/wide extension:py"},
                lambda b: b["items"],
                "last",
            ),
        )
        for path, base, items, rel in surfaces:
            for sent, served in (
                (None, 30),  # unsent: real's default
                (30, 30),
                (100, 100),  # at the cap
                (101, 100),  # one over: the cap, not an error
                (500, 100),
            ):
                params = dict(base) if sent is None else {**base, "per_page": sent}
                r = c.get(path, headers=h, params=params)
                assert r.status_code == 200, (path, params)
                assert len(items(r.json())) == served, (path, params)
                expected = 2 if rel == "next" else -(-120 // served)
                assert f"page={expected}" in _link_rels(r.headers["Link"])[rel], (path, params)
        # ...and the two numbers are real's, not the server's settings
        assert (gh.PER_PAGE_DEFAULT, gh.PER_PAGE_MAX) == (30, 100)
        assert Settings.model_fields["default_page_size"].default == 100
        assert Settings.model_fields["max_page_size"].default == 1000


@pytest.mark.parametrize(
    "route",
    [
        "issues/{number}",
        "issues/{number}/comments",
        "issues/comments/{number}",
        "pulls/{number}",
        "pulls/{number}/reviews",
        "pulls/{number}/comments",
        "pulls/{number}/commits",
        "pulls/{number}/files",
        "pulls/comments/{number}",
        "git/ref/pull/{number}/head",
        "git/ref/pull/{number}/merge",
    ],
)
def test_github_a_path_number_it_cannot_read_is_the_unknown_number_404(
    gh_client, gh_admin_h, gh_org, route
):
    """A path number that is not an integer (`²` included), or one outside 64 bits (see
    store.github_by_number), gets the 404 an unknown number gets on that route, byte for byte, as
    real answers both; `²` was measured on all eleven routes. A number of 4,301 digits, one more
    than `int()` converts, makes a path real answers with its empty 414 on each route but
    `pulls/{number}`, which answers the 404
    (``backlot.routers.github._refuse_a_long_line_or_path``).

    The routes that declare the number an `int` match `notanint` and then fail to validate it, and
    that has to be the route's 404 rather than a 422: `{"detail": [...]}` would announce itself as
    the mock's own default, and an envelope would not, so a status real never sends would read as
    measured.
    """
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/codebase/"
    unknown = c.get(base + route.format(number="999999999"), headers=gh_admin_h)
    assert unknown.status_code == 404
    numbers = {
        n: n for n in ("notanint", "²", "-01", "9223372036854775808", "-9223372036854775809")
    }
    numbers["4301 digits"] = "1" * 4301
    answers = {
        label: (r.status_code, r.content)
        for label, number in numbers.items()
        for r in [c.get(base + route.format(number=number), headers=gh_admin_h)]
    }
    long = (404, unknown.content) if route == "pulls/{number}" else (414, b"")
    assert answers == dict.fromkeys(numbers, (404, unknown.content)) | {"4301 digits": long}


def test_github_path_number_spellings(gh_client, gh_admin_h, gh_org):
    """Spellings of an issue, pull or comment number across all nine numeric path routes, each
    answered as real answers it (``backlot.routers.github._read_path_number``)."""
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/diffable/"
    num = synth.github_number("gh-diff-pr-declared")
    rc_id = c.get(f"{base}pulls/{num}/comments", headers=gh_admin_h).json()[0]["id"]
    ic_id = c.get(f"{base}issues/{num}/comments", headers=gh_admin_h).json()[0]["id"]

    routes = [
        ("issues/{n}", num, "ruby"),
        ("issues/{n}/comments", num, "ruby"),
        ("issues/comments/{n}", ic_id, "ruby"),
        ("pulls/{n}", num, "digits"),
        ("pulls/{n}/reviews", num, "decimal"),
        ("pulls/{n}/comments", num, "ruby"),
        ("pulls/{n}/commits", num, "ruby"),
        ("pulls/{n}/files", num, "ruby"),
        ("pulls/comments/{n}", rc_id, "ruby"),
    ]

    answered, expected = {}, {}
    for tmpl, value, mode in routes:
        s = str(value)
        grouped = f"{s[:1]}_{s[1:]}"
        plain = c.get(base + tmpl.format(n=s), headers=gh_admin_h)
        unknown = c.get(base + tmpl.format(n="999999999"), headers=gh_admin_h)
        assert plain.status_code == 200, tmpl
        assert unknown.status_code == 404, tmpl
        ok, miss = (200, plain.content), (404, unknown.content)

        cases = {
            f"0{s}": ok,
            f"00{s}": ok,
            f"%20{s}": ok,
            f"{s}%20": ok,
            f"%09{s}": ok,
            f"%0A{s}": ok,
            f"%0B{s}": ok,
            f"%0C{s}": ok,
            f"%0D{s}": ok,
            f"{s}.0": ok,
            f"{s}.00": ok,
            f"{s}.x": ok,
            f"{s}.json": ok,
            f"{s}.": ok,
            f"{s}abc": ok,
            f"{s}e0": ok,
            f"{s}ex": ok,
            f"{s}_": ok,
            f"%2B{s}": miss if mode == "digits" else ok,
            f"%20%2B{s}": miss if mode == "digits" else ok,
            f"0d{s}": ok if mode == "ruby" else miss,
            f"0D{s}": ok if mode == "ruby" else miss,
            grouped: ok if mode == "ruby" else miss,
            f"{s}.5": miss if mode == "decimal" else ok,
            f"{s}.9": miss if mode == "decimal" else ok,
            f"{s}.5x": miss if mode == "decimal" else ok,
            f"{s}0e-1": ok if mode == "decimal" else miss,
            f"{s}e%2B0": ok,
            f"{s}e99999": miss if mode == "decimal" else ok,
            f"{s}e-99999": miss if mode == "decimal" else ok,
            f"{s}0.e-1": ok if mode == "decimal" else miss,
            f"{s}.e99999": miss if mode == "decimal" else ok,
            f"-{s}": miss,
            f"-0{s}": miss,
            f"%C2%A0{s}": miss,
            f"_{s}": miss,
            f"%2B%20{s}": miss,
            "abc": miss,
            f"x{s}": miss,
        }
        if tmpl == "pulls/{n}":
            cases["0" * 4301 + s] = ok
        for spelling, want in cases.items():
            key = (tmpl, f"0*4301+{s}" if len(spelling) > 100 else spelling)
            r = c.get(base + tmpl.format(n=spelling), headers=gh_admin_h)
            answered[key] = (r.status_code, r.content)
            expected[key] = want
    assert answered == expected


#: A `/github` path holding an escaped slash, a path real answers alike
#: (``backlot.main.route_a_github_path_the_way_github_does``), and the status of the two here.
_ESCAPED_SLASH_ROWS = [
    ("{gateway}%2Fissues%2F{issue}", "/repos/{org}/nope", 404),
    ("{gateway}%2Fbranches", "/repos/{org}/nope", 404),
    ("/repos/{org}%2Fgateway", "/nope", 404),
    ("/repos/{org}%252Fgateway", "/nope", 404),
    ("/orgs/{org}%2Frepos", "/orgs/nope", 404),
    ("/search%2Fcode?q=x", "/nope", 404),
    ("/agents%2Frepos/{org}/gateway/nosuch", "/nope", 404),
    ("{diffable}/statuses%2F", "/nope", 404),
    ("{gateway}/issues%2F{issue}", "/nope", 404),
    ("{gateway}/issues/{issue}%2F1", "{gateway}/issues/{issue}x", 200),
    ("{gateway}/issues/{issue}%2F", "{gateway}/issues/{issue}x", 200),
    ("{gateway}/issues/{issue}%2Fx", "{gateway}/issues/{issue}x", 200),
    ("{gateway}/issues/{issue}%2F1/comments", "{gateway}/issues/{issue}x/comments", 200),
    ("{gateway}/pulls/{pr}%2F1", "{gateway}/pulls/{pr}x", 200),
    ("{gateway}/issues/x%2F1", "{gateway}/issues/x", 404),
    ("{diffable}/branches/chore%2Frename", "{diffable}/branches/chore/rename", 200),
    ("{diffable}/branches/chore%2frename", "{diffable}/branches/chore/rename", 200),
    ("{diffable}/branches/chore%252Frename", "{diffable}/branches/nope", 404),
    ("{diffable}/commits/chore%2Frename", "{diffable}/commits/chore/rename", 200),
    ("{diffable}/git/ref/heads/chore%2Frename", "{diffable}/git/ref/heads/chore/rename", 200),
    ("{diffable}/git/ref/heads%2Fchore%2Frename", "{diffable}/git/ref/heads/chore/rename", 200),
    ("{diffable}/git/ref/heads%2Fchore%252Frename", "{diffable}/git/ref/heads/nope", 404),
    ("{diffable}/git/trees/chore%2Frename", "{diffable}/git/trees/chore/rename", 200),
    ("{diffable}/statuses/chore%2Frename", "{diffable}/statuses/chore/rename", 200),
    ("{codebase}/contents/src%2Fmain.py", "{codebase}/contents/src/main.py", 200),
    ("/repositories/{id}/branches/chore%2Frename", "{diffable}/branches/chore/rename", 200),
]


def test_github_an_escaped_slash_is_read_where_real_reads_it(gh_client, gh_admin_h, gh_org):
    """Each row's path answers here with the row's status, byte for byte the body of the path
    beside it, and the header names of that path that ``layered`` keeps."""
    c, _ = gh_client
    names = {
        **{
            f"{{{repo}}}": f"/repos/{gh_org}/{repo}" for repo in ("gateway", "diffable", "codebase")
        },
        "{org}": gh_org,
        "{issue}": str(synth.github_number("gh-issue-1")),
        "{pr}": str(synth.github_number("gh-pr-1")),
        "{id}": str(synth.github_user_id("diffable")),
    }

    def filled(path):
        for name, value in names.items():
            path = path.replace(name, value)
        return f"/github{path}"

    def layered(response):
        return [n for n in response.headers if n.startswith(("x-ratelimit-", "x-github-api-v"))]

    answered, expected = {}, {}
    for sent, control, status in _ESCAPED_SLASH_ROWS:
        r = c.get(filled(sent), headers=gh_admin_h)
        same = c.get(filled(control), headers=gh_admin_h)
        # the row is what went on the wire, not a spelling the client normalised first
        wire = r.request.url.raw_path.decode()
        answered[sent] = (wire, r.status_code, same.status_code, r.content, layered(r))
        expected[sent] = (filled(sent), status, status, same.content, layered(same))
    assert answered == expected


#: Rows for ``backlot.main.route_a_github_route_spelt_with_an_escape_as_sent``: a `/github` path,
#: the path it answers as, and the statuses of both here with no credential, the admin token and
#: `Bearer nope`. The last row's escape is in a segment its route reads as a parameter.
_ESCAPED_SEGMENT_ROWS = [
    ("/rate%5Flimit", "/nope", (404, 404, 404)),
    ("/rate%5flimit", "/nope", (404, 404, 404)),
    ("/%72ate_limit", "/nope", (404, 404, 404)),
    ("/rate%5Flimit?a=" + "q" * 8164, "/nope?a=" + "q" * 8164, (404, 404, 404)),
    ("/z%65n", "/nope", (404, 404, 404)),
    ("/rep%6Fs/{org}/codebase", "/nope", (404, 404, 404)),
    ("/rep%6Fs/{org}/codebase%2Fnope", "/nope", (404, 404, 404)),
    ("/rep%6Fs/{org}/codeb%00ase", "/nope", (404, 404, 404)),
    ("/repos/{org}/codebase/issue%73", "/nope", (404, 404, 404)),
    ("/repositories/{rid}/issue%73", "/nope", (404, 404, 404)),
    ("/re%70ositories/{rid}/issues", "/nope", (404, 404, 404)),
    ("/organizati%6Fns/{oid}/repos", "/nope", (404, 404, 404)),
    ("/organizations/{oid}/rep%6Fs", "/nope", (404, 404, 404)),
    ("/agent%73/repos/{org}/codebase/nosuch", "/nope", (404, 404, 404)),
    ("/agents/rep%6Fs/{org}/codebase/nosuch", "/nope", (404, 404, 404)),
    ("/rep%6Fs/{org}/codebase/contents/src%2Fmain.py", "/nope", (404, 404, 404)),
    ("/repos/{org}/codebase/c%6Fntents/src%2Fmain.py", "/nope", (404, 404, 404)),
    ("/repos/{org}/codebase/c%6Fntents/src/", "/nope", (404, 404, 404)),
    ("/repos/{org}/codebas%65", "/repos/{org}/codebase", (401, 200, 401)),
]


def test_github_an_escape_in_a_segment_a_route_spells_out_is_no_route(
    gh_client, gh_admin_h, gh_org
):
    c, _ = gh_client
    names = {
        "{org}": gh_org,
        "{rid}": str(synth.github_user_id("diffable")),
        "{oid}": str(synth.github_user_id(gh_org)),
    }
    senders = (
        ("no credential", {}),
        ("admin", gh_admin_h),
        ("bad", {"Authorization": "Bearer nope"}),
    )

    def filled(path):
        for name, value in names.items():
            path = path.replace(name, value)
        return f"/github{path}"

    def layered(response):
        return [n for n in response.headers if n.startswith(("x-ratelimit-", "x-github-api-v"))]

    answered, expected = {}, {}
    for sent, control, statuses in _ESCAPED_SEGMENT_ROWS:
        for (label, headers), status in zip(senders, statuses, strict=True):
            r = c.get(filled(sent), headers=headers)
            same = c.get(filled(control), headers=headers)
            # the row is what went on the wire, not a spelling the client normalised first
            wire = r.request.url.raw_path.decode()
            answered[(sent, label)] = (wire, r.status_code, same.status_code, r.content, layered(r))
            expected[(sent, label)] = (filled(sent), status, status, same.content, layered(same))
    assert answered == expected


_KEYS_DOCS = (
    "https://docs.github.com/rest/users/keys#list-public-ssh-keys-for-the-authenticated-user"
)
_DOCS = "https://docs.github.com/rest"
#: (path sent with no `Authorization`, and real's status and `documentation_url` for it).
_ESCAPED_LAST_SEGMENT_OWN_ANSWERS = [
    ("/user/k%65ys", 401, _KEYS_DOCS),
    ("/user/%6Beys", 401, _KEYS_DOCS),
    (
        "/user/gpg%5Fkeys",
        401,
        "https://docs.github.com/rest/users/gpg-keys#list-gpg-keys-for-the-authenticated-user",
    ),
    ("/gists/st%61rred", 401, "https://docs.github.com/rest/gists/gists#list-starred-gists"),
    (
        "/user/p%61ckages",
        401,
        "https://docs.github.com/rest/packages/packages#list-packages-for-the-authenticated-users-namespace",
    ),
    (
        "/user/block%73",
        401,
        "https://docs.github.com/rest/users/blocking#list-users-blocked-by-the-authenticated-user",
    ),
    (
        "/user/codespace%73",
        401,
        "https://docs.github.com/rest/codespaces/codespaces#list-codespaces-for-the-authenticated-user",
    ),
    (
        "/user/em%61ils",
        401,
        "https://docs.github.com/rest/users/emails#list-email-addresses-for-the-authenticated-user",
    ),
    (
        "/user/follower%73",
        401,
        "https://docs.github.com/rest/users/followers#list-followers-of-the-authenticated-user",
    ),
    (
        "/user/followin%67",
        401,
        "https://docs.github.com/rest/users/followers#list-the-people-the-authenticated-user-follows",
    ),
    (
        "/user/installation%73",
        401,
        "https://docs.github.com/rest/apps/installations#list-app-installations-accessible-to-the-user-access-token",
    ),
    (
        "/user/interaction-limit%73",
        401,
        "https://docs.github.com/rest/interactions/user#get-interaction-restrictions-for-your-public-repositories",
    ),
    (
        "/user/issue%73",
        404,
        "https://docs.github.com/rest/issues/issues#list-user-account-issues-assigned-to-the-authenticated-user",
    ),
    (
        "/user/marketplace_purchase%73",
        401,
        "https://docs.github.com/rest/apps/marketplace#list-subscriptions-for-the-authenticated-user",
    ),
    (
        "/user/migration%73",
        401,
        "https://docs.github.com/rest/guides/getting-started-with-the-rest-api#authentication",
    ),
    (
        "/user/org%73",
        401,
        "https://docs.github.com/rest/orgs/orgs#list-organizations-for-the-authenticated-user",
    ),
    (
        "/user/public_email%73",
        401,
        "https://docs.github.com/rest/users/emails#list-public-email-addresses-for-the-authenticated-user",
    ),
    (
        "/user/repository_invitation%73",
        401,
        "https://docs.github.com/rest/collaborators/invitations#list-repository-invitations-for-the-authenticated-user",
    ),
    (
        "/user/social_account%73",
        401,
        "https://docs.github.com/rest/users/social-accounts#list-social-accounts-for-the-authenticated-user",
    ),
    (
        "/user/ssh_signing_k%65ys",
        401,
        "https://docs.github.com/rest/users/ssh-signing-keys#list-ssh-signing-keys-for-the-authenticated-user",
    ),
    (
        "/user/st%61rred",
        401,
        "https://docs.github.com/rest/guides/getting-started-with-the-rest-api#authentication",
    ),
    (
        "/user/subscription%73",
        401,
        "https://docs.github.com/rest/guides/getting-started-with-the-rest-api#authentication",
    ),
    (
        "/user/team%73",
        404,
        "https://docs.github.com/rest/teams/teams#list-teams-for-the-authenticated-user",
    ),
]
_KEYS_401 = (401, _KEYS_DOCS, ("core", "1"), "2022-11-28")
_REQUIRES_AUTHENTICATION = (401, _DOCS, ("core", "1"), None)
_UNCOUNTED_401 = (401, _DOCS, (None, None), None)
_VERSION_400 = (400, _DOCS, ("core", "1"), None)
_NOT_FOUND = (404, _DOCS, ("core", "1"), None)
#: (method, path sent, what the request carries, and real's status, `documentation_url`,
#: `x-ratelimit-resource` and `x-ratelimit-used`, and version echo): the version and the
#: `Authorization` header beside `_ESCAPED_LAST_SEGMENT_OWN_ANSWERS`, and the methods, the spellings
#: with no escape and the escapes elsewhere in the path that real does not answer that way.
_ESCAPED_LAST_SEGMENT_ROWS = [
    (
        "GET",
        "/user/%6beys",
        {"headers": {"X-GitHub-Api-Version": "2026-03-10"}},
        (401, _KEYS_DOCS, ("core", "1"), "2026-03-10"),
    ),
    ("GET", "/user/k%65ys", {"headers": {"Authorization": ""}}, _KEYS_401),
    ("GET", "/user/k%65ys", {"headers": {"Authorization": "Digest x"}}, _KEYS_401),
    ("GET", "/user/k%65ys", {"headers": {"Authorization": "Basic eDp5"}}, _KEYS_401),
    ("GET", "/user/k%65ys", {"headers": {"Authorization": "Bearer nope"}}, _UNCOUNTED_401),
    ("GET", "/user/k%65ys", {"headers": {"X-GitHub-Api-Version": "1999-01-01"}}, _VERSION_400),
    (
        "GET",
        "/user/k%65ys",
        {"headers": {"Authorization": "Digest x", "X-GitHub-Api-Version": "1999-01-01"}},
        _VERSION_400,
    ),
    (
        "GET",
        "/user/k%65ys",
        {"headers": {"Authorization": "Basic eDp5", "X-GitHub-Api-Version": "1999-01-01"}},
        _VERSION_400,
    ),
    ("POST", "/user/k%65ys", {"json": {}}, _NOT_FOUND),
    ("GET", "/user/keys", {}, _REQUIRES_AUTHENTICATION),
    ("GET", "/user/teams", {}, _REQUIRES_AUTHENTICATION),
    ("GET", "/user/issues", {}, _REQUIRES_AUTHENTICATION),
    ("GET", "/user/keys/%31", {}, _REQUIRES_AUTHENTICATION),
    ("DELETE", "/user/keys/%31", {}, _UNCOUNTED_401),
    ("GET", "/%75ser/keys", {}, _NOT_FOUND),
    ("GET", "/%67ists/starred", {}, _NOT_FOUND),
    ("GET", "/user/k%65ys/1", {}, _NOT_FOUND),
    ("GET", "/user/k%65ys/", {}, _NOT_FOUND),
    ("GET", "/notification%73", {}, _NOT_FOUND),
    ("GET", "/gist%73", {}, _NOT_FOUND),
    ("GET", "/us%65r", {}, _NOT_FOUND),
    ("GET", "/user/memberships/org%73", {}, _NOT_FOUND),
    ("GET", "/user/docker/conflict%73", {}, _NOT_FOUND),
]


def test_github_an_escape_in_the_last_segment_of_an_unserved_operation_is_its_own_refusal(
    gh_client,
):
    from backlot.routers.github import RateLimitWindows

    c, _ = gh_client
    own = [
        ("GET", sent, {}, (status, docs, ("core", "1"), "2022-11-28"))
        for sent, status, docs in _ESCAPED_LAST_SEGMENT_OWN_ANSWERS
    ]
    answered, expected = {}, {}
    for method, sent, carries, answer in own + _ESCAPED_LAST_SEGMENT_ROWS:
        c.app.state.github_rate_limits = RateLimitWindows()
        r = c.request(method, f"/github{sent}", **carries)
        # the row is what went on the wire, not a spelling the client normalised first
        answered[(method, sent, repr(carries))] = (
            r.request.url.raw_path.decode(),
            r.status_code,
            r.json()["documentation_url"],
            (r.headers.get("x-ratelimit-resource"), r.headers.get("x-ratelimit-used")),
            r.headers.get("x-github-api-version-selected"),
        )
        expected[(method, sent, repr(carries))] = (f"/github{sent}", *answer)
    assert answered == expected


def test_github_a_wrong_method_is_not_dressed_as_a_measured_answer(gh_client, gh_admin_h, gh_org):
    """Every route here declares GET, so a wrong method that reaches the router is refused by
    Starlette with `http.HTTPStatus(405).phrase` — a string no measurement attributes to real, which
    answers a wrong method per endpoint rather than uniformly (an unauthenticated
    `POST /repos/{owner}/{repo}` is real's 401 Requires authentication, measured).

    So it keeps FastAPI's `detail`, which says plainly that the mock is answering. The envelope is
    for the errors whose wording was measured. `HEAD` is not a wrong method here: real answers it
    on each of the seven routes measured, and so does Backlot on all of its own, see
    `test_github_a_head_is_the_get_with_the_body_left_off`.
    """
    c, _ = gh_client
    r = c.post(f"/github/repos/{gh_org}/codebase", headers=gh_admin_h)
    assert r.status_code == 405
    assert r.json() == {"detail": "Method Not Allowed"}


_TOKEN_SHAPED = {"Authorization": "Basic " + base64.b64encode(b"x:ghp_" + b"A" * 36).decode()}
#: The two shapes real refuses out of a `Basic` value in a counted window.
_COUNTED_TOKEN_SHAPED = [
    {"Authorization": "Basic " + base64.b64encode(b"x:" + b"a" * 40).decode()},
    {"Authorization": "Basic " + base64.b64encode(b"x:GHP_" + b"A" * 36).decode()},
]


#: (method, path, whether it is refused, the status a caller it does not refuse gets). The first
#: sixty-four are in `backlot.routers.github._PUBLISHED_NOT_SERVED`, the thirteenth as the
#: `/orgs/{}` path `/organizations/{id}` is rewritten to, the fourteenth on a path whose
#: slash-terminated spelling a route matches, and the thirty-seven after the two custom-pattern dry
#: runs on `contents`, `git/refs`, `git/matching-refs`, `tarball`, `zipball`, `compare`,
#: `rules/branches`, `branches/rename`, `commits/comments` and the writes to
#: `branches/{}/protection` and its sub-resources, whose parameter takes one or more segments; the
#: next two are in `_ROUTED_UNPUBLISHED`; the next four are baseline rows that `_ROUTED_AS` and
#: `_NOT_ROUTED` keep out of it, and the five after them a second segment where the operation's
#: parameter takes one; the two after them are no operation, though a parsed URL ends the first at
#: its decoded `#` and a `missing_param` row of the baseline spells the second's path; the next is a
#: method GitHub does not publish on a path whose `PATCH` it does, which real answered a bad bearer
#: with its 404; the two after it are paths under `/agents/automations/{}` that real answered 404
#: for every credential; the six after them are paths outside the two agent families
#: (`backlot.routers.github.under_an_agent_family`), which real answered 404 for every credential
#: too; and the last two are no GitHub request at all.
_UNSERVED_ROWS = [
    ("PATCH", "/github/repos/{org}/codebase", True, 405),
    ("DELETE", "/github/repos/{org}/codebase", True, 405),
    ("POST", "/github/repos/{org}/codebase/forks", True, 404),
    ("GET", "/github/user/packages", True, 404),
    ("DELETE", "/github/user/keys/1", True, 404),
    ("PUT", "/github/teams/1/repos/{org}/codebase", True, 404),
    ("GET", "/github/repos/{org}/codebase/copilot/code-review/settings", True, 404),
    ("POST", "/github/repos/{org}/codebase/pulls/1/copilot-code-review", True, 404),
    ("POST", "/github/user/issue-types", True, 404),
    ("DELETE", "/github/user/issue-fields/1", True, 404),
    ("GET", "/github/repos/{org}/codebase/planning-statuses", True, 404),
    ("GET", "/github/repos/{org}/codebase/actions/artifacts/1/zip", True, 404),
    ("GET", "/github/organizations/1/settings/billing/usage", True, 404),
    ("POST", "/github/repos/{org}/codebase/git/trees", True, 404),
    ("POST", "/github/repos/{org}/codebase/issues/1/artifacts", True, 404),
    ("GET", "/github/repos/{org}/codebase/pulls/1/artifacts", True, 404),
    *(
        (method, "/github/repos/{org}/codebase/pulls/1/artifacts/1", True, 404)
        for method in ("GET", "PUT", "PATCH", "DELETE")
    ),
    ("POST", "/github/repos/{org}/codebase/code-scanning/agentic-autofixes", True, 404),
    ("GET", "/github/repos/{org}/codebase/dependabot/updates/1", True, 404),
    ("POST", "/github/repos/{org}/codebase/dependabot/updates", True, 404),
    ("POST", "/github/repos/{org}/codebase/dependabot/updates/multi-ecosystem-groups/x", True, 404),
    (
        "POST",
        "/github/repos/{org}/codebase/security-advisories/GHSA-gc5v-m9x4-r6x2/comments",
        True,
        404,
    ),
    ("POST", "/github/repos/{org}/codebase/secret-scanning/custom-patterns/dry-runs", True, 404),
    ("GET", "/github/orgs/{org}/secret-scanning/custom-patterns/dry-runs/1", True, 404),
    ("PUT", "/github/repos/{org}/codebase/contents/a", True, 405),
    ("PUT", "/github/repos/{org}/codebase/contents/a/b", True, 405),
    ("DELETE", "/github/repos/{org}/codebase/git/refs/x", True, 404),
    ("DELETE", "/github/repos/{org}/codebase/git/refs/heads/x", True, 404),
    ("GET", "/github/repos/{org}/codebase/zipball/a", True, 404),
    ("GET", "/github/repos/{org}/codebase/zipball/a/b", True, 404),
    ("DELETE", "/github/repos/{org}/codebase/contents/a/b", True, 405),
    ("PATCH", "/github/repos/{org}/codebase/git/refs/heads/x", True, 404),
    ("GET", "/github/repos/{org}/codebase/git/matching-refs/heads/x", True, 404),
    ("GET", "/github/repos/{org}/codebase/tarball/a/b", True, 404),
    ("GET", "/github/repos/{org}/codebase/compare/a...b/c", True, 404),
    ("GET", "/github/repos/{org}/codebase/rules/branches/a/b", True, 404),
    *(
        (
            method,
            "/github/repos/{org}/codebase/branches/a/b/protection" + rest,
            True,
            404,
        )
        for rest, methods in (
            ("", ("DELETE", "PUT")),
            ("/enforce_admins", ("DELETE", "POST")),
            ("/required_pull_request_reviews", ("DELETE", "PATCH")),
            ("/required_signatures", ("DELETE", "POST")),
            ("/required_status_checks", ("DELETE", "PATCH")),
            ("/required_status_checks/contexts", ("DELETE", "POST", "PUT")),
            ("/restrictions", ("DELETE",)),
            ("/restrictions/apps", ("DELETE", "POST", "PUT")),
            ("/restrictions/teams", ("DELETE", "POST", "PUT")),
            ("/restrictions/users", ("DELETE", "POST", "PUT")),
        )
        for method in methods
    ),
    ("POST", "/github/repos/{org}/codebase/branches/a/b/rename", True, 404),
    ("POST", "/github/repos/{org}/codebase/commits/a/b/comments", True, 404),
    ("GET", "/github/agents/automations/available-tools", True, 404),
    ("GET", "/github/agents/automations/1/tasks", True, 404),
    ("GET", "/github/repos/{org}/codebase/actions/artifacts/1/tar", False, 404),
    ("POST", "/github/repos/{org}/codebase/releases/1/assets", False, 404),
    ("GET", "/github/repos/{org}/codebase/dependabot/runner-settings", False, 404),
    ("PUT", "/github/repos/{org}/codebase/dependabot/runner-settings", False, 404),
    ("DELETE", "/github/repos/{org}/codebase/hooks/1/2", False, 404),
    ("DELETE", "/github/gists/1/2", False, 404),
    ("DELETE", "/github/repos/{org}/codebase/releases/1/2", False, 404),
    ("GET", "/github/repos/{org}/codebase/git/commits/a/b", False, 404),
    (
        "GET",
        "/github/repos/{org}/codebase/dependency-graph/compare/a...b/c",
        False,
        404,
    ),
    ("GET", "/github/zen%23", False, 404),
    ("GET", "/github/repos/{org}/codebase/issues%3Fsince", False, 404),
    ("PUT", "/github/orgs/{org}", False, 405),
    ("GET", "/github/agents/automations/1/nosuch", False, 404),
    ("GET", "/github/agents/automations/x/y/z", False, 404),
    ("GET", "/github/agents//repos/{org}/codebase/nosuch", False, 404),
    ("GET", "/github/agents/reposx/{org}/codebase", False, 404),
    ("GET", "/github/agents/nosuchthing", False, 404),
    ("GET", "/github/agents", False, 404),
    ("GET", "/github/agentsx/repos/{org}/codebase/nosuch", False, 404),
    ("GET", "/github/agents/tas\N{KELVIN SIGN}s/1/nosuch", False, 404),
    ("GET", "/zen", False, 404),
    ("GET", "/agents/repos/{org}/codebase/nosuch", False, 404),
]

#: (method, path): real's status for a `Basic` value that names no token, sent with no body, where
#: it is not the 401 "Requires authentication"
#: (`backlot.routers.github.refuse_an_unserved_operation`).
_BASIC_NO_TOKEN_STATUS = {
    ("PATCH", "/github/repos/{org}/codebase"): 400,
    ("DELETE", "/github/repos/{org}/codebase"): 404,
    ("POST", "/github/repos/{org}/codebase/forks"): 404,
    ("PUT", "/github/teams/1/repos/{org}/codebase"): 404,
    ("POST", "/github/repos/{org}/codebase/git/trees"): 404,
    ("GET", "/github/repos/{org}/codebase/actions/artifacts/1/zip"): 404,
    ("GET", "/github/organizations/1/settings/billing/usage"): 404,
    ("GET", "/github/repos/{org}/codebase/pulls/1/artifacts"): 404,
    ("GET", "/github/repos/{org}/codebase/pulls/1/artifacts/1"): 404,
    ("PUT", "/github/repos/{org}/codebase/pulls/1/artifacts/1"): 404,
    ("PATCH", "/github/repos/{org}/codebase/pulls/1/artifacts/1"): 404,
    ("DELETE", "/github/repos/{org}/codebase/pulls/1/artifacts/1"): 404,
    ("POST", "/github/repos/{org}/codebase/code-scanning/agentic-autofixes"): 404,
    ("GET", "/github/repos/{org}/codebase/dependabot/updates/1"): 404,
    ("POST", "/github/repos/{org}/codebase/dependabot/updates"): 404,
    ("POST", "/github/repos/{org}/codebase/dependabot/updates/multi-ecosystem-groups/x"): 404,
}


@pytest.mark.parametrize("method, path, refused, status", _UNSERVED_ROWS)
def test_github_an_unserved_operation_is_refused_for_its_credential_first(
    gh_client, gh_admin_h, gh_org, method, path, refused, status
):
    """Each refused row answers what :func:`backlot.routers.github.refuse_an_unserved_operation`
    records of real: the credential's 401 with no header, with or without a version, and for each
    header that carries no credential, then for a token that does not resolve, then the version's
    400, counted, ahead of the router's answer to the admin token and of the refusal of a `Basic`
    value that names no token, each carrying the version echo. A row not refused is the router's
    answer for any caller. Real was measured on each row but the last and the two custom-pattern dry
    runs with a bad bearer, an unknown scheme and a bearer after a tab, with each header below on
    each refused row before the dry runs, and with no header on the first eleven and on the nine
    from `pulls/1/artifacts` to `dependabot/updates/multi-ecosystem-groups/x`, those nine on a
    repository that does not exist. The two dry runs were measured with no header, unpinned and
    pinned to `1999-01-01`, `Bearer nope`, `Digest x`, and `Basic Zm9vOmJhcg==`, unpinned and pinned
    (their baseline note). Real answered the unpinned `Basic` value there with the feature 404 a
    token gets, `Feature not available…`, where this test asserts the 401 Backlot gives them, and a
    token's 404 there carries that message too, where the admin token here gets the router's 404.
    On `issues/1/artifacts`, the `security-advisories` comments and the two under
    `/agents/automations`, two of those headers have no answer of real's: a bearer after a tab that
    resolves was not sent on those two writes, and `Basic Zm9vOmJhcg==` on the two under
    `/agents/automations` was answered 403 "API rate limit exceeded" with no `x-ratelimit-*`. On
    `git/matching-refs`, `tarball`, `zipball`, `compare` and `rules/branches` real answered
    `Digest x` with the public repository's 200 list of refs, 302 to the archive, 404 for the
    comparison or 200 `[]` of rules, and a bearer after a tab with 401 "Bad credentials"; here
    `Digest x` is 401 "Requires authentication", and a bearer after a tab on a row of
    `_TAB_BEARER_ROWS` is asserted there. On `planning-statuses` real asked for no credential: no
    header, `Basic Zm9vOmJhcg==` and each header below that carries none but `Bearer<TAB>nope` were
    its 404 with the echo, or the version's 400 when pinned to `1999-01-01`, and `Bearer<TAB>nope`
    was 401 "Bad credentials"; here each of those but the pinned `Basic` value is 401 "Requires
    authentication", and a bearer after a tab on a row of `_COUNTED_APART_ROWS` is asserted there.

    On the two refused rows under `/agents` no version is read
    (`backlot.routers.github.honours_api_version`): their answers carry no echo, and a pinned
    unknown version is no 400 and keeps the five `x-ratelimit-*`.
    """
    c, _ = gh_client
    url = path.format(org=gh_org)
    bad_version = {"X-GitHub-Api-Version": "1999-01-01"}
    tab_admin = "Bearer\t" + gh_admin_h["Authorization"].split(" ", 1)[1]
    if not refused:
        for headers in (
            {},
            {"Authorization": "Bearer nope"},
            {"Authorization": "Digest x"},
            {"Authorization": "Bearer\tnope"},
            gh_admin_h,
            bad_version,
        ):
            assert c.request(method, url, headers=headers).status_code == status, headers
        return
    # (headers, whether the 401 carries the five `x-ratelimit-*`)
    no_credential = [({}, method in ("GET", "POST")), (bad_version, method in ("GET", "POST"))]
    no_credential += [
        ({"Authorization": value, **bad_version}, False)
        for value in ("Digest x", "nope", "", "Bearer\tnope", "Basic\t!!!!", tab_admin)
        if value != "Bearer\tnope"
        or ((method, path) not in _TAB_BEARER_ROWS and (method, path) not in _COUNTED_APART_ROWS)
    ]
    for headers, counted in no_credential:
        r = c.request(method, url, headers=headers)
        assert (r.status_code, r.json()["message"]) == (401, "Requires authentication"), headers
        assert "x-github-api-version-selected" not in r.headers, headers
        assert any(name.startswith("x-ratelimit-") for name in r.headers) == counted, headers
    for headers in (
        {"Authorization": "Bearer nope", **bad_version},
        _TOKEN_SHAPED,
        {**_TOKEN_SHAPED, **bad_version},
    ):
        bad = c.request(method, url, headers=headers)
        assert (bad.status_code, bad.json()["message"]) == (401, "Bad credentials"), headers
        assert "x-github-api-version-selected" not in bad.headers, headers
        assert not any(name.startswith("x-ratelimit-") for name in bad.headers), headers
    basic = {"Authorization": "Basic Zm9vOmJhcg=="}
    agents = url.startswith("/github/agents")
    basic_status = _BASIC_NO_TOKEN_STATUS.get((method, path), 401)
    for headers, answered in ((gh_admin_h, status), (basic, basic_status)):
        r = c.request(method, url, headers=headers)
        assert r.status_code == answered, headers
        assert any(name.startswith("x-ratelimit-") for name in r.headers), headers
        if agents:
            # No version is read on an `/agents` path
            # (`backlot.routers.github.honours_api_version`): no echo, and a pinned unknown version
            # is the same answer with the five `x-ratelimit-*`.
            assert "x-github-api-version-selected" not in r.headers, headers
            unversioned = c.request(method, url, headers={**headers, **bad_version})
            assert unversioned.status_code == answered, headers
            assert "x-github-api-version-selected" not in unversioned.headers, headers
            assert any(name.startswith("x-ratelimit-") for name in unversioned.headers), headers
            continue
        assert r.headers["x-github-api-version-selected"] == "2022-11-28", headers
        unversioned = c.request(method, url, headers={**headers, **bad_version})
        assert (unversioned.status_code, unversioned.json()["message"]) == (400, "Bad Request")
        assert any(name.startswith("x-ratelimit-") for name in unversioned.headers), headers


@pytest.mark.parametrize(
    "method, path, documentation_url, body",
    [
        (
            "PATCH",
            "/github/repos/{org}/codebase",
            "https://docs.github.com/rest/repos/repos#update-a-repository",
            {},
        ),
        (
            "DELETE",
            "/github/repos/{org}/codebase",
            "https://docs.github.com/rest/repos/repos#delete-a-repository",
            None,
        ),
        (
            "POST",
            "/github/repos/{org}/codebase/forks",
            "https://docs.github.com/rest/repos/forks#create-a-fork",
            None,
        ),
        (
            "PUT",
            "/github/teams/1/repos/{org}/codebase",
            "https://docs.github.com/rest/teams/teams#add-or-update-team-repository-permissions-legacy",
            None,
        ),
        (
            "POST",
            "/github/repos/{org}/codebase/git/trees",
            "https://docs.github.com/rest/git/trees#create-a-tree",
            {},
        ),
        (
            "GET",
            "/github/repos/{org}/codebase/actions/artifacts/1/zip",
            "https://docs.github.com/rest/actions/artifacts#download-an-artifact",
            None,
        ),
        (
            "GET",
            "/github/orgs/{org}/settings/billing/usage",
            "https://docs.github.com/rest/billing/usage#get-billing-usage-report-for-an-organization",
            None,
        ),
        (
            "GET",
            "/github/repos/{org}/codebase/pulls/1/artifacts",
            "https://docs.github.com/rest/pulls/artifacts#list-pull-request-artifacts",
            None,
        ),
        (
            "GET",
            "/github/repos/{org}/codebase/pulls/1/artifacts/1",
            "https://docs.github.com/rest/pulls/artifacts#get-a-pull-request-artifact",
            None,
        ),
        (
            "PUT",
            "/github/repos/{org}/codebase/pulls/1/artifacts/1",
            "https://docs.github.com/rest/pulls/artifacts#create-or-update-a-pull-request-artifact",
            None,
        ),
        (
            "PATCH",
            "/github/repos/{org}/codebase/pulls/1/artifacts/1",
            "https://docs.github.com/rest/pulls/artifacts#update-a-pull-request-artifact",
            None,
        ),
        (
            "DELETE",
            "/github/repos/{org}/codebase/pulls/1/artifacts/1",
            "https://docs.github.com/rest/pulls/artifacts#delete-a-pull-request-artifact",
            None,
        ),
        (
            "POST",
            "/github/repos/{org}/codebase/code-scanning/agentic-autofixes",
            "https://docs.github.com/rest/code-scanning/code-scanning#send-code-scanning-alerts-to-agentic-autofix",
            None,
        ),
        (
            "GET",
            "/github/repos/{org}/codebase/dependabot/updates/1",
            "https://docs.github.com/rest/dependabot/updates#get-a-dependabot-version-update-job",
            None,
        ),
        (
            "POST",
            "/github/repos/{org}/codebase/dependabot/updates",
            "https://docs.github.com/rest/dependabot/updates#trigger-a-dependabot-version-update",
            None,
        ),
        (
            "POST",
            "/github/repos/{org}/codebase/dependabot/updates/multi-ecosystem-groups/x",
            "https://docs.github.com/rest/dependabot/updates#trigger-dependabot-version-updates-for-a-multi-ecosystem-group",
            None,
        ),
    ],
)
def test_github_a_basic_value_without_a_token_gets_an_unserved_operation_404(
    gh_client, gh_org, method, path, documentation_url, body
):
    """Each operation's answer and documentation anchor match the api.github.com measurement
    recorded by :func:`backlot.routers.github.refuse_an_unserved_operation`, each request counted.
    """
    c, _ = gh_client
    url = path.format(org=gh_org)
    headers = {"Authorization": "Basic eDp5"}
    if method == "PATCH":
        headers["Content-Type"] = "application/json"
    kwargs = {} if body is None else {"json": body}
    response = c.request(method, url, headers=headers, **kwargs)
    assert (response.status_code, response.json()) == (
        404,
        {
            "message": "Not Found",
            "documentation_url": documentation_url,
            "status": "404",
        },
    )
    assert response.headers["x-github-api-version-selected"] == "2022-11-28"
    used = int(response.headers["x-ratelimit-used"])
    again = c.request(method, url, headers=headers, **kwargs)
    assert int(again.headers["x-ratelimit-used"]) == used + 1


#: Bodies of `PATCH /repos/{owner}/{repo}` sent with `Authorization: Basic eDp5` and
#: `Content-Type: application/json` to a repository that does not exist, each with real's status and
#: message (`backlot.routers.github._a_repository_update_refusal`).
_REPOSITORY_UPDATE_BODIES = [
    (b"[]", 400, "Body should be a JSON object"),
    (b"null", 400, "Body should be a JSON object"),
    (b'"x"', 400, "Body should be a JSON object"),
    (b"[" * 1000 + b"]" * 1000, 400, "Body should be a JSON object"),
    (b" ", 400, "Body should be a JSON object"),
    (b"\t", 400, "Body should be a JSON object"),
    (b"\n", 400, "Body should be a JSON object"),
    (b"\r\n", 400, "Body should be a JSON object"),
    (b"\x0b", 400, "Body should be a JSON object"),
    (b"\x0c", 400, "Body should be a JSON object"),
    (b"x", 400, "Problems parsing JSON"),
    (b'{"a":1}x', 400, "Problems parsing JSON"),
    (b'{"a":NaN}', 400, "Problems parsing JSON"),
    (b'{"a":"\xff"}', 400, "Problems parsing JSON"),
    (b"{}", 404, "Not Found"),
    (b"  {}  ", 404, "Not Found"),
    (b'{"value":' + b"9" * 5000 + b"}", 404, "Not Found"),
    (b'{"a":' + b"[" * 1000 + b"]" * 1000 + b"}", 404, "Not Found"),
    (b'{"a":' + b"[" * 50 + b"]" * 50 + b"}", 404, "Not Found"),
]


def test_github_a_basic_value_without_a_token_updating_a_repository_is_answered_by_its_body(
    gh_client, gh_org
):
    """Each body is answered as `_REPOSITORY_UPDATE_BODIES` records real, each request counted."""
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/codebase"
    headers = {"Authorization": "Basic eDp5", "Content-Type": "application/json"}
    documentation_url = "https://docs.github.com/rest/repos/repos#update-a-repository"
    answers = []
    for content, _, _ in _REPOSITORY_UPDATE_BODIES:
        r = c.patch(url, headers=headers, content=content)
        echo = r.headers["x-github-api-version-selected"]
        answers.append((r.status_code, r.json(), echo, r.headers["x-ratelimit-used"]))
    assert answers == [
        (
            status,
            {"message": message, "documentation_url": documentation_url, "status": str(status)},
            "2022-11-28",
            str(used),
        )
        for used, (_, status, message) in enumerate(_REPOSITORY_UPDATE_BODIES, start=1)
    ]


_UNSERVED_SEARCH_PATHS = (
    "/github/search/commits",
    "/github/search/labels",
    "/github/search/repositories",
    "/github/search/topics",
    "/github/search/users",
)
_MISSING_Q_BODY = {
    "message": "Validation Failed",
    "documentation_url": "https://docs.github.com/v3/search",
    "errors": [{"resource": "Search", "field": "q", "code": "missing"}],
    "status": "422",
}
_MISSING_REPO_ID_BODY = {
    "message": "Validation Failed",
    "documentation_url": "https://docs.github.com/rest/search/search#search-labels",
    "status": "422",
}

#: (method, path, message, `documentation_url`) — the answer a credential that resolves gets on
#: each secret-scanning custom-pattern operation, as
#: `backlot.routers.github.refuse_an_unserved_operation` serves it.
_SECRET_SCANNING_CUSTOM_PATTERN_ROWS = (
    (
        "GET",
        "/github/repos/{org}/codebase/secret-scanning/custom-patterns",
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#list-repository-custom-patterns",
    ),
    (
        "POST",
        "/github/repos/{org}/codebase/secret-scanning/custom-patterns",
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-create-repository-custom-patterns",
    ),
    (
        "DELETE",
        "/github/repos/{org}/codebase/secret-scanning/custom-patterns",
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-delete-repository-custom-patterns",
    ),
    (
        "GET",
        "/github/repos/{org}/codebase/secret-scanning/custom-patterns/dry-runs/1",
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#get-bulk-dry-run-status-for-repository-custom-patterns",
    ),
    (
        "DELETE",
        "/github/repos/{org}/codebase/secret-scanning/custom-patterns/dry-runs/1",
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#cancel-bulk-dry-run-for-repository-custom-patterns",
    ),
    (
        "POST",
        "/github/repos/{org}/codebase/secret-scanning/custom-patterns/dry-runs",
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-dry-run-repository-custom-patterns",
    ),
    (
        "PATCH",
        "/github/repos/{org}/codebase/secret-scanning/custom-patterns/1",
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#update-a-repository-custom-pattern",
    ),
    (
        "GET",
        "/github/orgs/{org}/secret-scanning/custom-patterns",
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#list-organization-custom-patterns",
    ),
    (
        "POST",
        "/github/orgs/{org}/secret-scanning/custom-patterns",
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-create-organization-custom-patterns",
    ),
    (
        "DELETE",
        "/github/orgs/{org}/secret-scanning/custom-patterns",
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-delete-organization-custom-patterns",
    ),
    (
        "GET",
        "/github/orgs/{org}/secret-scanning/custom-patterns/dry-runs/1",
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#get-bulk-dry-run-status-for-organization-custom-patterns",
    ),
    (
        "DELETE",
        "/github/orgs/{org}/secret-scanning/custom-patterns/dry-runs/1",
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#cancel-bulk-dry-run-for-organization-custom-patterns",
    ),
    (
        "POST",
        "/github/orgs/{org}/secret-scanning/custom-patterns/dry-runs",
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-dry-run-organization-custom-patterns",
    ),
    (
        "PATCH",
        "/github/orgs/{org}/secret-scanning/custom-patterns/1",
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#update-an-organization-custom-pattern",
    ),
)


def test_github_custom_patterns_answer_a_token_with_the_404_of_the_missing_feature(
    gh_client, gh_admin_h, gh_user_tokens, gh_org
):
    """Each secret-scanning custom-pattern operation answers a credential that resolves with the
    404 a repository or an organization without GitHub Advanced Security gets, with the
    operation's own `documentation_url`, the version echo and the five `x-ratelimit-*`, counted,
    as :func:`backlot.routers.github.refuse_an_unserved_operation` serves it, and with the 404
    `Not Found` on an organization or a repository the caller cannot see. A path beside them
    that is no operation keeps the plain 404 `Not Found`, and a `Basic` value that names no token
    keeps the refusal every baseline gap gets."""
    c, _ = gh_client
    answers = []
    for method, path, message, documentation_url in _SECRET_SCANNING_CUSTOM_PATTERN_ROWS:
        r = c.request(method, path.format(org=gh_org), headers=gh_admin_h)
        answers.append((method, r.status_code, r.json(), r.headers, message, documentation_url))
    for method, status, body, headers, message, documentation_url in answers:
        assert (status, body) == (
            404,
            {"message": message, "documentation_url": documentation_url, "status": "404"},
        ), method
        assert headers["x-github-api-version-selected"] == "2022-11-28", method
        assert headers["x-ratelimit-resource"] == "core", method
    assert [int(headers["x-ratelimit-used"]) for _, _, _, headers, _, _ in answers] == list(
        range(1, len(_SECRET_SCANNING_CUSTOM_PATTERN_ROWS) + 1)
    )
    # Another owner, a repository that does not exist, and one the caller cannot see
    bob = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}
    for method, path, _, documentation_url in _SECRET_SCANNING_CUSTOM_PATTERN_ROWS:
        unseen = [(path.format(org="another-org"), gh_admin_h)]
        if "/codebase/" in path:
            path = path.format(org=gh_org)
            unseen.append((path.replace("/codebase/", "/no-such-repo/"), gh_admin_h))
            unseen.append((path.replace("/codebase/", "/vault/"), bob))
        for named, headers in unseen:
            r = c.request(method, named, headers=headers)
            assert (r.status_code, r.json()) == (
                404,
                {"message": "Not Found", "documentation_url": documentation_url, "status": "404"},
            ), (method, named)
    beside = c.get(
        f"/github/repos/{gh_org}/codebase/secret-scanning/custom-patternz", headers=gh_admin_h
    )
    assert (beside.status_code, beside.json()) == (
        404,
        {
            "message": "Not Found",
            "documentation_url": "https://docs.github.com/rest",
            "status": "404",
        },
    )
    shared = c.get(
        f"/github/repos/{gh_org}/codebase/secret-scanning/custom-patterns",
        headers={"Authorization": "Basic Zm9vOmJhcg=="},
    )
    assert shared.status_code == 401
    assert shared.json()["message"] == "Requires authentication"


@pytest.mark.parametrize("path", _UNSERVED_SEARCH_PATHS)
def test_github_unserved_searches_refuse_missing_query_ahead_of_credential(
    gh_client, gh_admin_h, path
):
    """`backlot.routers.github._an_unserved_search_refusal`'s 422 for a missing or blank `q` comes
    ahead of the 401 for no token, where `Bearer nope` is the 401 `Bad credentials` and a non-blank
    `q` on the four non-label searches goes on to the 401 without a token."""
    c, _ = gh_client
    bad_version = {"X-GitHub-Api-Version": "1999-01-01"}

    for query in ("", "?q=", "?q=%20"):
        for headers, limit in (
            ({}, "10"),
            ({"Authorization": "Digest x"}, "10"),
            (gh_admin_h, "30"),
        ):
            r = c.get(path + query, headers=headers)
            assert (r.status_code, r.json()) == (422, _MISSING_Q_BODY), (query, headers)
            assert r.headers["x-github-api-version-selected"] == "2022-11-28", (query, headers)
            assert (r.headers["x-ratelimit-resource"], r.headers["x-ratelimit-limit"]) == (
                "search",
                limit,
            ), (query, headers)
    for query in ("?q=%09", "?q=%C2%A0"):
        for headers in ({}, gh_admin_h):
            r = c.get(path + query, headers=headers)
            assert (r.status_code, r.json()) == (422, _MISSING_Q_BODY), (query, headers)

    for value in ("nope", "", "Basic eDp5", "Basic\t!!!!"):
        r = c.get(path, headers={"Authorization": value})
        assert (r.status_code, r.json()) == (422, _MISSING_Q_BODY), value
        assert r.headers["x-github-api-version-selected"] == "2022-11-28", value
        assert (r.headers["x-ratelimit-resource"], r.headers["x-ratelimit-limit"]) == (
            "search",
            "10",
        ), value

    # Unsupported version runs ahead of the missing-q 422 and carries no echo.
    for headers, limit in (
        (bad_version, "10"),
        ({"Authorization": "Digest x", **bad_version}, "10"),
        ({**gh_admin_h, **bad_version}, "30"),
    ):
        r = c.get(path, headers=headers)
        assert (r.status_code, r.json()["message"]) == (400, "Bad Request"), headers
        assert "x-github-api-version-selected" not in r.headers, headers
        assert (r.headers["x-ratelimit-resource"], r.headers["x-ratelimit-limit"]) == (
            "search",
            limit,
        ), headers

    # A credential that arrived and did not resolve is refused ahead of version and query.
    for headers in (
        {"Authorization": "Bearer nope"},
        {"Authorization": "Bearer nope", **bad_version},
        _TOKEN_SHAPED,
    ):
        bad = c.get(path, headers=headers)
        assert (bad.status_code, bad.json()["message"]) == (401, "Bad credentials"), headers
        assert "x-github-api-version-selected" not in bad.headers, headers
        assert not any(name.startswith("x-ratelimit-") for name in bad.headers), headers

    tab_bad = c.get(path, headers={"Authorization": "Bearer\tnope"})
    assert (tab_bad.status_code, tab_bad.json()["message"]) == (401, "Bad credentials")
    assert "x-github-api-version-selected" not in tab_bad.headers
    assert (tab_bad.headers["x-ratelimit-resource"], tab_bad.headers["x-ratelimit-limit"]) == (
        "search",
        "10",
    )

    if path != "/github/search/labels":
        for query in ("?q=x", "?q=%1F"):
            for headers in ({}, {"Authorization": "Digest x"}):
                r = c.get(path + query, headers=headers)
                assert (r.status_code, r.json()["message"]) == (
                    401,
                    "Requires authentication",
                ), (query, headers)
        tok_r = c.get(path + "?q=x", headers=gh_admin_h)
        assert tok_r.status_code == 404


def test_github_search_labels_refuses_missing_repository_id_ahead_of_credential(
    gh_client, gh_admin_h
):
    """On `/search/labels` with a non-blank `q`, a missing or blank `repository_id` answers real's
    `#search-labels` 422 ahead of a credential, while `repository_id` present keeps `401` without
    a token and `404` with one (`backlot.routers.github._an_unserved_search_refusal`)."""
    c, _ = gh_client
    path = "/github/search/labels"
    bad_version = {"X-GitHub-Api-Version": "1999-01-01"}

    for query in (
        "?q=x",
        "?q=%1F",
        "?q=x&repository_id=",
        "?q=x&repository_id=%20",
        "?q=x&repository_id=%C2%A0",
    ):
        for headers, limit in (
            ({}, "10"),
            ({"Authorization": "Digest x"}, "10"),
            (gh_admin_h, "30"),
        ):
            r = c.get(path + query, headers=headers)
            assert (r.status_code, r.json()) == (422, _MISSING_REPO_ID_BODY), (query, headers)
            assert r.headers["x-github-api-version-selected"] == "2022-11-28"
            assert (r.headers["x-ratelimit-resource"], r.headers["x-ratelimit-limit"]) == (
                "search",
                limit,
            )

    for headers, limit in (
        (bad_version, "10"),
        ({"Authorization": "Digest x", **bad_version}, "10"),
        ({**gh_admin_h, **bad_version}, "30"),
    ):
        r = c.get(path + "?q=x", headers=headers)
        assert (r.status_code, r.json()["message"]) == (400, "Bad Request"), headers
        assert "x-github-api-version-selected" not in r.headers, headers
        assert (r.headers["x-ratelimit-resource"], r.headers["x-ratelimit-limit"]) == (
            "search",
            limit,
        ), headers

    bad = c.get(path + "?q=x", headers={"Authorization": "Bearer nope"})
    assert (bad.status_code, bad.json()["message"]) == (401, "Bad credentials")
    assert not any(name.startswith("x-ratelimit-") for name in bad.headers)

    for query in ("?q=x&repository_id=1", "?q=x&repository_id=%1F"):
        for headers in ({}, {"Authorization": "Digest x"}):
            r = c.get(path + query, headers=headers)
            assert (r.status_code, r.json()["message"]) == (
                401,
                "Requires authentication",
            ), (query, headers)
    tok_r = c.get(path + "?q=x&repository_id=1", headers=gh_admin_h)
    assert tok_r.status_code == 404


#: (method, path, whether a request with no `Authorization` header is counted) on the paths
#: `backlot.routers.github.under_an_agent_family` takes, each as real answered it on 2026-10-30.
_AGENT_FAMILY_ROWS = [
    ("GET", "/github/agents/repos/{org}/codebase/nosuch", True),
    ("GET", "/github/agents/repos/{org}/codebase/automations/1/nosuch", True),
    ("GET", "/github/agents/tasks/1/nosuch", True),
    ("GET", "/github/agents/repos/{org}/codebase", True),
    ("GET", "/github/agents/repos/{org}/codebase/", True),
    ("GET", "/github/agents/repos/{org}", True),
    ("GET", "/github/agents/repos", True),
    ("GET", "/github/agents/tasks/", True),
    ("GET", "/github/agents/repos/{org}//nosuch", True),
    ("GET", "/github/Agents/repos/{org}/codebase/nosuch", True),
    ("GET", "/github/agents/REPOS/{org}/codebase/nosuch", True),
    ("HEAD", "/github/agents/repos/{org}/codebase/nosuch", True),
    ("POST", "/github/agents/repos/{org}/codebase/nosuch", True),
    ("PUT", "/github/agents/repos/{org}/codebase/nosuch", False),
    ("PATCH", "/github/agents/repos/{org}/codebase/nosuch", False),
    ("DELETE", "/github/agents/repos/{org}/codebase/nosuch", False),
    ("OPTIONS", "/github/agents/repos/{org}/codebase/nosuch", False),
]


@pytest.mark.parametrize("method, path, counted", _AGENT_FAMILY_ROWS)
def test_github_the_agent_families_ask_for_a_credential_on_any_path(
    gh_client, gh_org, method, path, counted
):
    """Each row is refused for its credential as
    `backlot.routers.github.refuse_a_credential_on_an_agent_path` records of real, with
    `1999-01-01` pinned and without."""
    c, _ = gh_client
    url = path.format(org=gh_org)
    bad_version = {"X-GitHub-Api-Version": "1999-01-01"}
    no_credential = [({}, counted), (bad_version, counted)]
    no_credential += [
        ({"Authorization": value}, False)
        for value in ("", "Digest x", "Bearer\tnope", "Basic Zm9vOmJhcg==")
    ]
    for headers, five in no_credential:
        r = c.request(method, url, headers=headers)
        assert (r.status_code, r.headers["content-type"]) == (
            401,
            "application/json; charset=utf-8",
        ), headers
        if method != "HEAD":
            assert r.json()["message"] == "Requires authentication", headers
        assert "x-github-api-version-selected" not in r.headers, headers
        assert any(name.startswith("x-ratelimit-") for name in r.headers) == five, headers
    for headers in (
        {"Authorization": "Bearer nope"},
        {"Authorization": "Bearer nope", **bad_version},
    ):
        bad = c.request(method, url, headers=headers)
        assert bad.status_code == 401, headers
        if method != "HEAD":
            assert bad.json()["message"] == "Bad credentials", headers
        assert not any(name.startswith("x-ratelimit-") for name in bad.headers), headers


_COPILOT = (
    b'{"code":"copilot_plan_required","error":"forbidden",'
    b'"message":"This API requires a valid Copilot license."}\n'
)
_TEXT_404 = (404, "text/plain", b"404 page not found\n")


#: (method, path, the status, media type and body a token that resolves is answered) on rows of
#: `_AGENT_FAMILY_ROWS`, as real answered them on 2026-10-30.
_AGENT_FAMILY_TOKEN_ROWS = [
    *[(m, path, _TEXT_404) for m, path, _ in _AGENT_FAMILY_ROWS if m == "GET"],
    *[
        (m, "/github/agents/repos/{org}/codebase/nosuch", (403, "application/json", _COPILOT))
        for m in ("POST", "PUT", "PATCH", "DELETE")
    ],
]


@pytest.mark.parametrize("method, path, answer", _AGENT_FAMILY_TOKEN_ROWS)
def test_github_a_token_on_an_agent_family_is_answered_by_its_backend(
    gh_client, gh_admin_h, gh_org, method, path, answer
):
    """A token that resolves is answered as
    `backlot.routers.github.refuse_a_credential_on_an_agent_path` records of real, the version
    read by nobody, with the five `x-ratelimit-*` counted. Its own test, not columns of the one
    above: `OPTIONS` and `HEAD` have no row here."""
    c, _ = gh_client
    url = path.format(org=gh_org)
    for headers in (gh_admin_h, {**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"}):
        r = c.request(method, url, headers=headers)
        media = r.headers["content-type"].split(";")[0]
        assert (r.status_code, media, r.content) == answer, headers
        assert "x-github-api-version-selected" not in r.headers, headers
        assert r.headers["x-ratelimit-resource"] == "core", headers
    used = int(c.request(method, url, headers=gh_admin_h).headers["x-ratelimit-used"])
    assert int(c.request(method, url, headers=gh_admin_h).headers["x-ratelimit-used"]) == used + 1


_NO_CREDENTIAL = "Requires authentication"


@pytest.mark.parametrize(
    "headers, status, message, echo, five",
    [
        ({}, 401, _NO_CREDENTIAL, "2022-11-28", True),
        ({"X-GitHub-Api-Version": "2026-03-10"}, 401, _NO_CREDENTIAL, "2026-03-10", True),
        ({"X-GitHub-Api-Version": "1999-01-01"}, 400, "Bad Request", None, True),
        ({"Authorization": ""}, 401, _NO_CREDENTIAL, "2022-11-28", True),
        ({"Authorization": "Digest x"}, 401, _NO_CREDENTIAL, "2022-11-28", True),
        ({"Authorization": "Digest x", "X-GitHub-Api-Version": "1999-01-01"}, 400, "Bad Request",
         None, True),
        ({"Authorization": "Basic Zm9vOmJhcg=="}, 401, _NO_CREDENTIAL, "2022-11-28", True),
        ({"Authorization": "Bearer\tnope"}, 401, "Bad credentials", None, True),
        ({"Authorization": "Bearer nope"}, 401, "Bad credentials", None, False),
        ({"Authorization": "Bearer nope", "X-GitHub-Api-Version": "1999-01-01"}, 401,
         "Bad credentials", None, False),
        (_TOKEN_SHAPED, 401, "Bad credentials", None, False),
        ({**_TOKEN_SHAPED, "X-GitHub-Api-Version": "1999-01-01"}, 401, "Bad credentials", None,
         False),
    ],
)  # fmt: skip
def test_github_deleting_the_installation_token_is_answered_as_a_served_route(
    gh_client, headers, status, message, echo, five
):
    """Each row is real's answer as the comment on `refuse_an_unserved_operation` records it: the
    status, the message, the version echo and whether the five `x-ratelimit-*` ride on it, and a
    second request leaves `used` where the first put it."""
    c, _ = gh_client
    first = c.delete("/github/installation/token", headers=headers)
    assert (first.status_code, first.json()["message"]) == (status, message), headers
    assert first.headers.get("x-github-api-version-selected") == echo, headers
    assert ("x-ratelimit-used" in first.headers) is five, headers
    if five:
        second = c.delete("/github/installation/token", headers=headers)
        assert second.headers["x-ratelimit-used"] == first.headers["x-ratelimit-used"], headers


#: For each read of `backlot.routers.github._READS_REAL_SERVES_WITHOUT_A_CREDENTIAL` a bearer
#: after a tab was sent to on api.github.com, by how much its "Bad credentials" moved the `used`
#: a bearer after a tab on `/zen` reads (measured as
#: `_a_tab_credential_on_a_read_real_serves_without_one` records).
_TAB_BEARER_ROWS = {
    ("GET", "/github/"): 1,
    ("GET", "/github/codes_of_conduct"): 1,
    ("GET", "/github/emojis"): 1,
    ("GET", "/github/events"): 1,
    ("GET", "/github/gists/public"): 1,
    ("GET", "/github/gitignore/templates"): 1,
    ("GET", "/github/licenses"): 1,
    ("GET", "/github/licenses/mit"): 1,
    ("GET", "/github/meta"): 1,
    ("GET", "/github/octocat"): 1,
    ("GET", "/github/users/{org}/repos"): 1,
    ("GET", "/github/zen"): 1,
    ("GET", "/github/repos/{org}/codebase/actions/artifacts"): 1,
    ("GET", "/github/repos/{org}/codebase/commits"): 1,
    ("GET", "/github/repos/{org}/codebase/compare/a...b"): 1,
    ("GET", "/github/repos/{org}/codebase/compare/a...b/c"): 1,
    ("GET", "/github/repos/{org}/codebase/contributors"): 1,
    ("GET", "/github/repos/{org}/codebase/git/matching-refs/x"): 1,
    ("GET", "/github/repos/{org}/codebase/git/matching-refs/heads/x"): 1,
    ("GET", "/github/repos/{org}/codebase/labels"): 1,
    ("GET", "/github/repos/{org}/codebase/languages"): 1,
    ("GET", "/github/repos/{org}/codebase/releases"): 1,
    ("GET", "/github/repos/{org}/codebase/rules/branches/master"): 1,
    ("GET", "/github/repos/{org}/codebase/rules/branches/a/b"): 1,
    ("GET", "/github/repos/{org}/codebase/tarball/a"): 0,
    ("GET", "/github/repos/{org}/codebase/tarball/a/b"): 0,
    ("GET", "/github/repos/{org}/codebase/zipball/a"): 0,
    ("GET", "/github/repos/{org}/codebase/zipball/a/b"): 0,
}


def test_github_a_bearer_after_a_tab_on_a_read_real_serves_without_a_credential(gh_client, gh_org):
    """Each read is answered as
    `backlot.routers.github._a_tab_credential_on_a_read_real_serves_without_one` records, and sent
    between two `/zen` leaves their `used` one more than its row apart."""
    c, _ = gh_client
    tab = {"Authorization": "Bearer\tnope"}
    before = int(c.get("/github/zen", headers=tab).headers["x-ratelimit-used"])
    for (method, path), moves in _TAB_BEARER_ROWS.items():
        r = c.request(method, path.format(org=gh_org), headers=tab)
        after = int(c.get("/github/zen", headers=tab).headers["x-ratelimit-used"])
        assert (r.status_code, r.json()["message"]) == (401, "Bad credentials"), path
        assert "x-github-api-version-selected" not in r.headers, path
        assert r.headers["x-ratelimit-limit"] == "60", path
        assert r.headers["x-ratelimit-resource"] == "core", path
        assert after == before + 1 + moves, path
        before = after


#: The operations of `backlot.routers.github._UNSERVED_COUNTED_APART` a bearer after a tab was
#: sent to on api.github.com (measured as `_a_tab_credential_counted_apart` records).
_COUNTED_APART_ROWS = [
    ("POST", "/github/markdown"),
    ("GET", "/github/advisories"),
    ("GET", "/github/repos/{org}/codebase/planning-statuses"),
]


def test_github_a_bearer_after_a_tab_on_an_operation_counted_apart(gh_client, gh_org):
    """Each operation, sent each of the headers below, is answered as
    `backlot.routers.github._a_tab_credential_counted_apart` records, and the nine requests count
    in one window of their own: each reads the `used` the one before it read, one higher, and a
    `/zen` sent after them reads its own window as only its own requests left it."""
    c, _ = gh_client
    tab = {"Authorization": "Bearer\tnope"}
    pinned = {**tab, "X-GitHub-Api-Version": "1999-01-01"}
    zen = int(c.get("/github/zen", headers=tab).headers["x-ratelimit-used"])
    used = None
    for headers in (tab, {"Authorization": "token\tnope"}, pinned):
        for method, path in _COUNTED_APART_ROWS:
            r = c.request(method, path.format(org=gh_org), headers=headers)
            assert (r.status_code, r.json()["message"]) == (401, "Bad credentials"), (path, headers)
            assert "x-github-api-version-selected" not in r.headers, (path, headers)
            assert r.headers["x-ratelimit-limit"] == "60", (path, headers)
            assert r.headers["x-ratelimit-resource"] == "core", (path, headers)
            if used is not None:
                assert int(r.headers["x-ratelimit-used"]) == used + 1, (path, headers)
            used = int(r.headers["x-ratelimit-used"])
    after = int(c.get("/github/zen", headers=tab).headers["x-ratelimit-used"])
    assert after == zen + 1


_NO_CREDENTIAL_ROUTES = {
    "org teams": "orgs/{org}/teams",
    "collaborators": "repos/{org}/gateway/collaborators",
    "repo teams": "repos/{org}/gateway/teams",
    "protection": "repos/{org}/gateway/branches/main/protection",
    "code search": "search/code?q=x",
}
_REFUSED_COUNTED = (401, "Requires authentication", None, True)
_REFUSED_UNCOUNTED = (401, "Requires authentication", None, False)
_V1999 = {"X-GitHub-Api-Version": "1999-01-01"}
_BASIC_ROUTES = ("org teams", "collaborators", "repo teams", "protection")
_NO_CREDENTIAL_ROWS = [
    pytest.param(
        _V1999,
        dict.fromkeys(_NO_CREDENTIAL_ROUTES, _REFUSED_COUNTED),
        id="no header, an unsupported version",
    ),
    pytest.param(
        {"Authorization": "Foo bar", **_V1999},
        dict.fromkeys(_NO_CREDENTIAL_ROUTES, _REFUSED_UNCOUNTED),
        id="an unknown scheme",
    ),
    pytest.param(
        {"Authorization": "Digest x", **_V1999},
        dict.fromkeys(_NO_CREDENTIAL_ROUTES, _REFUSED_UNCOUNTED),
        id="digest",
    ),
    pytest.param(
        {"Authorization": "Bearer\tnope", **_V1999},
        dict.fromkeys(_NO_CREDENTIAL_ROUTES, _REFUSED_UNCOUNTED),
        id="a bearer after a tab",
    ),
    pytest.param(
        {"Authorization": "token"},
        dict.fromkeys(_NO_CREDENTIAL_ROUTES, (401, "Bad credentials", None, False)),
        id="token with no value",
    ),
    pytest.param(
        _TOKEN_SHAPED,
        dict.fromkeys(_NO_CREDENTIAL_ROUTES, (401, "Bad credentials", None, False)),
        id="basic, shaped like a token that does not resolve",
    ),
    pytest.param(
        {**_TOKEN_SHAPED, **_V1999},
        dict.fromkeys(_NO_CREDENTIAL_ROUTES, (401, "Bad credentials", None, False)),
        id="basic, shaped like a token, an unsupported version",
    ),
    *(
        pytest.param(
            headers,
            dict.fromkeys(_NO_CREDENTIAL_ROUTES, (401, "Bad credentials", None, True)),
            id=f"basic, a counted token shape {i}{label}",
        )
        for i, shaped in enumerate(_COUNTED_TOKEN_SHAPED)
        for label, headers in (("", shaped), (", an unsupported version", {**shaped, **_V1999}))
    ),
    pytest.param(
        {"Authorization": "Basic eDp5", **_V1999},
        dict.fromkeys(_BASIC_ROUTES, (400, "Bad Request", None, True)),
        id="basic, an unsupported version",
    ),
    # `Basic eDp5` (`x:y`) names no token: each route's own answer to a caller with none
    pytest.param(
        {"Authorization": "Basic eDp5"},
        {
            "org teams": (401, "Requires authentication", "2022-11-28", True),
            "collaborators": (401, "Requires authentication", "2022-11-28", True),
            "repo teams": (404, "Not Found", "2022-11-28", True),
            "protection": (404, "Not Found", "2022-11-28", True),
        },
        id="basic",
    ),
]


@pytest.mark.parametrize("headers, answers", _NO_CREDENTIAL_ROWS)
def test_github_teams_collaborators_protection_and_code_search_refuse_no_credential_first(
    gh_client, gh_org, headers, answers
):
    """Each row is real's answer as `_refuse_an_anonymous_caller` records it: the status, the
    message, the version echo and whether the five `x-ratelimit-*` ride on it."""
    c, _ = gh_client
    answered = {}
    for route in answers:
        r = c.get(f"/github/{_NO_CREDENTIAL_ROUTES[route].format(org=gh_org)}", headers=headers)
        answered[route] = (
            r.status_code,
            r.json()["message"],
            r.headers.get("x-github-api-version-selected"),
            "x-ratelimit-limit" in r.headers,
        )
    assert answered == answers


def test_github_a_head_is_the_get_with_the_body_left_off(gh_client, gh_admin_h, gh_org):
    """Real answers a `HEAD` on each GitHub route measured as the `GET` with nothing in the body: the GET's
    status, its headers, `content-length` of the body the GET would have carried and `Link` where
    the GET has one. Measured against api.github.com on 2026-09-07 with `curl -I`, each `HEAD`
    beside its `GET` the same minute: `/repos/psf/requests` and `/repos/psf/requests/issues?per_page=2`
    200, the listing at `content-length: 9038` with its `Link`; `/search/code?q=…&per_page=1` 200
    with `Link` and code search's charset-less `application/json`; `/repos/psf/ghost-zz-9876` 404 at
    `content-length: 132`, the length of the GET's Not Found envelope; `/user` with no credential
    401 at 120; `/search/issues?q=` 422 at 219; `/search/code?q=…&per_page=abc` 400
    `text/plain; charset=utf-8` at 75, the length of the deserializer's own line. Seven endpoints,
    one rule, the errors included: they answer `HEAD` exactly as they answer `GET`, body length
    included.

    Every route here is declared `GET` alone, and FastAPI's ``APIRoute`` does not add `HEAD` to a
    GET route the way Starlette's ``Route`` does, so a `HEAD` was Starlette's 405 with `allow: GET`
    on all of them, whatever the GET would have answered: an existence check, `requests.head(url)`
    or `curl -I`, could not tell the repository that exists from the one that does not. It is
    answered by ``backlot.main.answer_head_as_the_get_without_its_body``, which runs the GET and
    keeps its headers, so the version echo, the charset and the id-path rewrite land on a `HEAD` by
    construction; each is asserted below so that the construction is not the only thing saying so.
    Real's description declares no `head` operation (none in the 2026-09-09 read) and neither does
    Backlot's OpenAPI document, so `backlot diff` and the MCP slice have no `HEAD` to read.
    Atlassian's and Notion's `HEAD` are measured too and answered the same way (see
    ``test_atlassian_a_head_is_the_get_without_its_body``, which pins the `content-length` Jira and
    Confluence disagree about, and ``test_notion_a_head_is_the_get_without_its_body``); a vendor
    whose `HEAD` is not measured answers it 405, Slack's below.
    """
    c, _ = gh_client
    codebase = f"/github/repos/{gh_org}/codebase"
    raw = {**gh_admin_h, "Accept": "application/vnd.github.raw"}
    repo_id = c.get(codebase, headers=gh_admin_h).json()["id"]
    rows = (
        (codebase, gh_admin_h, {}),
        (f"/github/repos/{gh_org}/diffable/issues", gh_admin_h, {"state": "all", "per_page": 1}),
        (f"{codebase}/contents/README.md", raw, {}),
        (f"/github/repositories/{repo_id}", gh_admin_h, {}),
        (f"/github/repos/{gh_org}/ghost-zz-9876", gh_admin_h, {}),
        ("/github/user/repos", {}, {}),
        ("/github/search/issues", gh_admin_h, {"q": ""}),
        ("/github/search/code", gh_admin_h, {"q": "extension:md", "per_page": 1}),
        ("/github/search/code", gh_admin_h, {"q": "extension:md", "per_page": "abc"}),
        (codebase, {**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"}, {}),
    )
    statuses = []
    for path, headers, params in rows:
        headers = {**headers, "Accept-Encoding": "identity"}
        with c.stream("GET", path, headers=headers, params=params) as get:
            wire = b"".join(get.iter_raw())
        head = c.head(path, headers=headers, params=params)
        assert head.status_code == get.status_code, (path, params)
        assert head.content == b"", (path, params)
        assert head.headers["content-length"] == get.headers["content-length"], (path, params)
        assert head.headers["content-length"] == str(len(wire)), (path, params)
        for name in ("content-type", "content-encoding", "link", "x-github-api-version-selected"):
            assert head.headers.get(name) == get.headers.get(name), (path, params, name)
        statuses.append(head.status_code)
    assert statuses == [200, 200, 200, 200, 404, 401, 422, 200, 400, 400]
    # ...and the headers the loop compared were there to compare: the listing's `Link` and version
    # echo, the raw representation's own type, code search's text/plain refusal at real's length
    listing = c.head(rows[1][0], headers=gh_admin_h, params=rows[1][2])
    assert "next" in _link_rels(listing.headers["Link"])
    assert listing.headers["X-GitHub-Api-Version-Selected"] == "2022-11-28"
    assert c.head(f"{codebase}/contents/README.md", headers=raw).headers["content-type"] == (
        "application/vnd.github.raw; charset=utf-8"
    )
    refused = c.head("/github/search/code", headers=gh_admin_h, params=rows[8][2])
    assert refused.headers["content-type"] == "text/plain; charset=utf-8"
    assert refused.headers["content-length"] == "75"
    assert "X-GitHub-Api-Version-Selected" not in refused.headers
    # no `head` operation was declared to get there
    spec = c.get("/openapi.json").json()
    assert not [
        p for p, item in spec["paths"].items() if p.startswith("/github") and "head" in item
    ]
    # ...and at the ASGI layer, where the test client cannot stand in for a server: Starlette's
    # TestClient drops a HEAD response's body itself (`testclient.py`, `if request.method != "HEAD"`),
    # so every `head.content == b""` above holds whether or not the middleware sent one, and it also
    # never frames a response by the scope's method the way uvicorn does (see the middleware's
    # docstring for what that framing did while the scope was left saying `GET`). So the messages
    # the app sends are read directly: the headers carry the GET's length, and no body byte follows
    # them.
    from tests._helpers import TestClient

    sent = []

    async def recording(scope, receive, send):
        async def record(message):
            sent.append(message)
            await send(message)

        await c.app(scope, receive, record)

    # No `with`: a second lifespan on the app would overwrite the state gh_client started.
    identity = {**gh_admin_h, "Accept-Encoding": "identity"}
    assert TestClient(recording).head(codebase, headers=identity).status_code == 200
    start = next(m for m in sent if m["type"] == "http.response.start")
    with c.stream("GET", codebase, headers=identity) as get:
        body = b"".join(get.iter_raw())
    assert dict(start["headers"])[b"content-length"] == str(len(body)).encode()
    assert sum(len(m.get("body", b"")) for m in sent if m["type"] == "http.response.body") == 0
    # a vendor whose `HEAD` is not measured is refused as before
    assert c.head("/slack/api/auth.test", headers=gh_admin_h).status_code == 405


#: A `HEAD` on an `/agents/automations` operation, and on an `/agents/repos` or `/agents/tasks`
#: one, with no `Authorization` or a bad bearer, and the `x-ratelimit-resource` of real's 401: the
#: credential is read before the 405 a token that resolves gets
#: (``backlot.errors.github.head_method_not_allowed``).
_AUTOMATIONS_HEAD_REFUSED_ROWS = [
    ("/agents/automations", {}, "core"),
    ("/agents/automations/2", {}, "core"),
    ("/agents/automations/1/tasks", {}, "core"),
    ("/agents/automations", {"Authorization": "Bearer nope"}, None),
    ("/agents/automations/2", {"Authorization": "Bearer nope"}, None),
    ("/agents/automations/1/tasks", {"Authorization": "Bearer nope"}, None),
    ("/agents/repos/psf/requests/tasks", {}, "core"),
    ("/agents/tasks/1", {"Authorization": "Bearer nope"}, None),
]


def test_github_a_head_on_an_agents_automations_operation_reads_the_credential_first(gh_client):
    """Each row is the 401, with no `allow`."""
    c, _ = gh_client
    answered, expected = {}, {}
    for path, headers, resource in _AUTOMATIONS_HEAD_REFUSED_ROWS:
        r = c.head(f"/github{path}", headers=headers)
        key = (path, headers.get("Authorization"))
        answered[key] = (
            r.status_code,
            r.headers.get("allow"),
            r.headers.get("x-ratelimit-resource"),
        )
        expected[key] = (401, None, resource)
    assert answered == expected


def test_github_a_path_failure_decides_the_answer_whatever_order_it_is_reported_in():
    """A request can fail on a path and a query parameter at once, and it has one answer: the 404
    the path failure earns. Reading the first error reported would make that answer depend on the
    order FastAPI happens to list them in, which is not a rule anyone could rely on.

    Unreachable on this surface today — the page parameters absorb and every other query parameter
    is a `str` — so the function is called directly, with the pair in both orders.
    """
    from backlot.errors import github as gh_errors

    path_err = {"loc": ("path", "number"), "msg": "not an integer"}
    query_err = {"loc": ("query", "per_page"), "msg": "not an integer"}
    route = "/github/repos/acme/codebase/issues/notanint"
    for errors in ([path_err, query_err], [query_err, path_err]):
        status, body = gh_errors.validation_body(route, errors)
        assert status == 404, [e["loc"] for e in errors]
        assert body["message"] == "Not Found"
    # ...and a query failure on its own is still the 422
    assert gh_errors.validation_body(route, [query_err])[0] == 422


def test_github_a_validation_failure_names_the_route_it_failed_on(gh_org):
    """One route answered two `documentation_url`s for its own 422: the hand-shaped q-less search
    named `v3/search` while anything reaching FastAPI's validator named the bare root, because the
    validation envelope was not given the path. It is now, so both halves agree.

    Called directly because the pagination parameters absorb rather than refuse, which leaves no
    query parameter on this surface that still reaches the validator.
    """
    from backlot.errors import github as gh_errors

    status, body = gh_errors.validation_body(
        "/github/search/issues", [{"loc": ("query", "per_page"), "msg": "nope"}]
    )
    assert status == 422
    assert body["documentation_url"] == "https://docs.github.com/v3/search"
    assert body["errors"] == [
        {"resource": "Request", "field": "per_page", "code": "invalid", "message": "nope"}
    ]


def _link_rels(header: str) -> dict:
    """The Link header's rel -> url map (RFC5988 `<url>; rel="name"`, comma-joined)."""
    rels = {}
    for part in header.split(", "):
        url, _, rel = part.partition("; ")
        rels[rel.removeprefix('rel="').rstrip('"')] = url.strip("<>")
    return rels


def test_github_the_issue_listing_pages_by_cursor_not_by_offset(gh_client, gh_admin_h, gh_org):
    """`/repos/{o}/{r}/issues` is the one listing real pages by CURSOR, and its header says so: only
    `next` and `prev`, each url carrying an opaque `after`/`before` beside the page number, and no
    header at all past the rows.

    Measured on api.github.com on 2026-09-04 against a repository with 12 open issues at
    `per_page=5` — page 1 answers `next` alone, page 2 `next, prev`, page 3 `prev` alone, pages 4
    and 99 nothing — where `/pulls` on the same server answers all four rels from `page=2`. The
    cursor is what selects the window: `?page=50` carrying page 1's `after` answers page 2's rows.
    So `rel="last"`, which every other listing here sends, would tell a client the size of a
    listing real never sizes for it.
    """
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/diffable/issues"
    args = {"state": "all", "per_page": 1}
    full = c.get(url, headers=gh_admin_h, params={"state": "all"}).json()
    assert len(full) > 2, "the walk this test measures needs more rows than a page holds"

    first = c.get(url, headers=gh_admin_h, params=args)
    assert set(_link_rels(first.headers["Link"])) == {"next"}
    assert f"after={quote(encode_cursor(1), safe='')}" in first.headers["Link"]

    second = c.get(
        _link_rels(first.headers["Link"])["next"].split("testserver", 1)[1], headers=gh_admin_h
    )
    assert second.json() == full[1:2]
    assert set(_link_rels(second.headers["Link"])) == {"next", "prev"}

    # the cursor decides the window, not the page carried beside it
    ahead = c.get(url, headers=gh_admin_h, params={**args, "page": 50, "after": encode_cursor(1)})
    assert ahead.json() == full[1:2]

    # the last row's page keeps `prev` alone, and the page after it carries no header
    last = c.get(url, headers=gh_admin_h, params={**args, "page": len(full)})
    assert set(_link_rels(last.headers["Link"])) == {"prev"}
    beyond = c.get(url, headers=gh_admin_h, params={**args, "page": len(full) + 1})
    assert beyond.json() == [] and "Link" not in beyond.headers


def test_github_a_page_url_names_the_repository_and_the_org_by_id(gh_client, gh_admin_h, gh_org):
    """Real's page urls name a repository and an organization by ID, where the resource urls in the
    very same response keep the login form.

    Measured on api.github.com on 2026-09-04: `/repos/brekkylab/enterprise-mock/collaborators` at
    `per_page=1` links `/repositories/1287077005/collaborators?per_page=1&page=2`,
    `/orgs/brekkylab/repos` links `/organizations/130592615/repos?…`, and a comment fetched in the
    same breath still carries `url: …/repos/psf/requests/issues/comments/…`. `/user/repos` keeps its
    own path — it names no owner to swap for an id.

    The id form has to RESOLVE, or the header hands a client a url it cannot follow: real answers
    200 on `/repositories/{id}/collaborators` directly, and so does Backlot (see
    ``resolve_github_id_paths`` in ``backlot.main``).
    """
    c, _ = gh_client
    rid, oid = synth.github_user_id("diffable"), synth.github_user_id(gh_org)
    url = f"/github/repos/{gh_org}/diffable/pulls"
    args = {"state": "all", "per_page": 1}

    nxt = _link_rels(c.get(url, headers=gh_admin_h, params=args).headers["Link"])["next"]
    assert f"/github/repositories/{rid}/pulls?" in nxt
    second = c.get(nxt.split("testserver", 1)[1], headers=gh_admin_h)
    assert second.json() == c.get(url, headers=gh_admin_h, params={**args, "page": 2}).json()
    # a resource url in that same body keeps the owner/repo form
    assert f"/repos/{gh_org}/diffable/" in second.json()[0]["url"]

    org_next = _link_rels(
        c.get(f"/github/orgs/{gh_org}/repos", headers=gh_admin_h, params={"per_page": 1}).headers[
            "Link"
        ]
    )["next"]
    assert f"/github/organizations/{oid}/repos?" in org_next
    assert c.get(org_next.split("testserver", 1)[1], headers=gh_admin_h).status_code == 200

    # the listing with no owner in its path is left alone, and an id that names nothing 404s
    user_next = _link_rels(
        c.get("/github/user/repos", headers=gh_admin_h, params={"per_page": 1}).headers["Link"]
    )["next"]
    assert "/github/user/repos?" in user_next
    assert c.get(f"/github/repositories/{rid + 1}/pulls", headers=gh_admin_h).status_code == 404

    # The id is the CORPUS's, not one minted from the spelling the caller used. Both segments
    # resolve in any case, so a page url built from the request path would name an id nothing
    # holds — and 404 the client that followed it.
    for path in (
        f"/github/repos/{gh_org}/DIFFABLE/pulls",
        f"/github/repos/{gh_org.upper()}/diffable/pulls",
    ):
        loud = _link_rels(c.get(path, headers=gh_admin_h, params=args).headers["Link"])["next"]
        assert f"/github/repositories/{rid}/pulls?" in loud, path
        assert c.get(loud.split("testserver", 1)[1], headers=gh_admin_h).status_code == 200, path
    loud_org = _link_rels(
        c.get(
            f"/github/orgs/{gh_org.upper()}/repos", headers=gh_admin_h, params={"per_page": 1}
        ).headers["Link"]
    )["next"]
    assert f"/github/organizations/{oid}/repos?" in loud_org
    assert c.get(loud_org.split("testserver", 1)[1], headers=gh_admin_h).status_code == 200


def test_github_an_id_path_answers_in_the_order_the_named_path_does(gh_client, gh_admin_h, gh_org):
    """An id that names nothing is refused the way a name that names nothing is, and in the same
    order: credentials first, existence second, so that no answer here tells an unauthenticated
    caller which ids the corpus holds (`canonical_id_path` says why that matters)."""
    c, _ = gh_client
    held, absent = synth.github_user_id("diffable"), synth.github_user_id("diffable") + 1
    for path in (
        f"/github/repositories/{held}/pulls",
        f"/github/repositories/{absent}/pulls",
        f"/github/repos/{gh_org}/diffable/pulls",
        f"/github/repos/{gh_org}/nosuchrepo/pulls",
    ):
        assert c.get(path).status_code == 401, path
    assert c.get(f"/github/repositories/{held}/pulls", headers=gh_admin_h).status_code == 200
    assert c.get(f"/github/repositories/{absent}/pulls", headers=gh_admin_h).status_code == 404


def test_github_an_id_two_repos_share_names_neither(tmp_path):
    """A corpus that holds both halves of a `github_user_id` collision — the ids are not unique,
    see `canonical_id_path` — answers for each name and 404s the id they share, rather
    than walking a client onto whichever of the two sorts first."""
    assert synth.github_user_id("repo485") == synth.github_user_id("repo4107")
    shared = synth.github_user_id("repo485")
    settings = build_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": f"gh-{name}",
                "repo": name,
                "subtype": "issue",
                "title": "hi",
                "content": "body",
                "visibility": "public",
                "author_email": "ava@acme.com",
            }
            for name in ("repo485", "repo4107")
        ],
        name="collide.jsonl",
    )
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        org = c.get("/_meta/users").json()["org"]
        for name in ("repo485", "repo4107"):
            assert c.get(f"/github/repos/{org}/{name}/issues", headers=h).status_code == 200, name
        assert c.get(f"/github/repositories/{shared}/issues", headers=h).status_code == 404


def test_github_only_the_offset_surfaces_write_the_size_the_caller_spelt(
    gh_client, gh_admin_h, monkeypatch
):
    """Which surfaces carry the caller's own spelling of `per_page` and which carry the size they
    applied. `/search/issues` and the listings carry the caller's; `/search/code` carries the size
    it applied, as the cursor listing does.

    Measured on api.github.com on 2026-09-04: `/search/code?q=…&per_page=500` on 1,808 hits links
    `per_page=100`, its own cap, and `?per_page=0` links `per_page=30`, where
    `/search/issues?…&per_page=500` links `per_page=500` and `/tags?per_page=abc` links
    `per_page=abc`. The cap is lowered here because no listing in the corpus spans a page of 100,
    so without it neither surface links a `next` to read the size off at all.
    """
    from backlot.routers import github as gh

    c, _ = gh_client
    monkeypatch.setattr(gh, "PER_PAGE_MAX", 2)
    code = c.get(
        "/github/search/code", headers=gh_admin_h, params={"q": "extension:md", "per_page": 500}
    )
    issues = c.get(
        "/github/search/issues",
        headers=gh_admin_h,
        params={"q": "repo:diffable is:pr", "per_page": 500},
    )
    assert "per_page=2" in _link_rels(code.headers["Link"])["next"]
    assert "per_page=500" in _link_rels(issues.headers["Link"])["next"]


def test_github_the_issue_listing_writes_a_page_number_only_where_one_was_claimed(
    gh_client, gh_admin_h, gh_org
):
    """Which requests get a page number in their cursor urls, which is the branch the route decides
    and the helper only carries out.

    Measured on api.github.com on 2026-09-04 at `per_page=2`: `?after=C` and `?page=1&after=C` both
    answer `next` and `prev` with no `page` in either url, where `?page=3&after=C` answers next=4
    and prev=2 and a request with no cursor at all answers next=2.
    """
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/diffable/issues"
    args = {"state": "all", "per_page": 1, "after": encode_cursor(1)}

    def pages(params):
        rels = _link_rels(c.get(url, headers=gh_admin_h, params=params).headers["Link"])
        return {
            rel: re.search(r"[?&]page=(\d+)", link).group(1) if "&page=" in link else None
            for rel, link in rels.items()
        }

    assert pages(args) == {"next": None, "prev": None}
    assert pages({**args, "page": 1}) == {"next": None, "prev": None}
    assert pages({**args, "page": 3}) == {"next": "4", "prev": "2"}
    assert pages({"state": "all", "per_page": 1}) == {"next": "2"}


def test_github_a_page_url_omits_a_page_size_the_caller_did_not_send(
    gh_client, gh_admin_h, gh_org, monkeypatch
):
    """A `per_page` the handler defaulted is not one the caller sent, so the page urls leave it out
    — the rule `_paged` already applies to a listing's filters, reaching the one parameter it
    builds itself.

    Real omits it: `psf/requests/tags` with no query links `?page=2` and `?page=6`, six pages of
    161 tags at its own default of 30, with no `per_page` anywhere, where `?per_page=1` links
    `per_page=1&page=2`. Search omits it the same way (measured on api.github.com on 2026-09-04).

    The default page size is lowered here because no listing in the corpus is longer than the 30
    rows a GitHub page defaults to, so nothing in it spans a page without a `per_page` to make it.
    """
    from backlot.routers import github as gh

    c, _ = gh_client
    url = f"/github/repos/{gh_org}/diffable/pulls"
    monkeypatch.setattr(gh, "PER_PAGE_DEFAULT", 1)
    unsent = c.get(url, headers=gh_admin_h, params={"state": "all"})
    nxt = _link_rels(unsent.headers["Link"])["next"]
    assert nxt.endswith("?state=all&page=2") and "per_page" not in nxt
    sent = c.get(url, headers=gh_admin_h, params={"state": "all", "per_page": 1})
    assert "per_page=1&page=2" in _link_rels(sent.headers["Link"])["next"]


def test_github_code_search_page_links_write_page_before_per_page(gh_client, gh_admin_h):
    """Each order the request sends its parameters in links the same url, in the order
    :func:`backlot.pagination.github_code_search_link_header` records."""
    c, _ = gh_client
    orders = (
        "q=extension:md&per_page=2&page=1",
        "q=extension:md&page=1&per_page=2",
        "per_page=2&q=extension:md",
    )
    answered = {}
    for qs in orders:
        r = c.get(f"/github/search/code?{qs}", headers=gh_admin_h)
        rels = _link_rels(r.headers.get("Link", ""))
        answered[qs] = (
            r.status_code,
            rels.get("next", "").partition("?")[2],
            rels.get("first", "").partition("?")[2],
        )
    assert answered == {
        qs: (200, "q=extension%3Amd&page=2&per_page=2", "q=extension%3Amd&page=1&per_page=2")
        for qs in orders
    }


@pytest.mark.parametrize(
    "path, q, page_one",
    [
        ("/github/search/code", "extension:md", {"next", "first", "last"}),
        ("/github/search/issues", "repo:diffable is:pr", {"next", "last"}),
    ],
)
def test_github_search_pages_with_a_link_header(gh_client, gh_admin_h, path, q, page_one):
    """Real pages a search response with an RFC5988 `Link` and sends none at all when the results
    fit on one page — but the two search routes do not page alike, and page 1 is where it shows:
    `/search/issues` answers `next, last` as every listing here does, `/search/code` `next, first,
    last` (:func:`backlot.pagination.github_code_search_link_header` for the rest of its rules).

    A search envelope reports `total_count`, so the header is not the only way to learn there is
    more — it is how a client that FOLLOWS links pages without composing a URL of its own, which is
    what every listing on this router already gives it.
    """
    c, _ = gh_client
    first = c.get(path, headers=gh_admin_h, params={"q": q, "per_page": 2, "page": 1})
    total = first.json()["total_count"]
    assert total > 2, "the fixture has to span more than one page for this to mean anything"
    assert set(_link_rels(first.headers["Link"])) == page_one

    # following `next` lands on the same query's second page -- the round-trip the encoding is for
    nxt = _link_rels(first.headers["Link"])["next"]
    second = c.get(nxt.split("testserver", 1)[1], headers=gh_admin_h)
    assert second.json()["total_count"] == total

    def ids(r):
        return {i["url"] for i in r.json()["items"]}

    assert ids(second) and not ids(second) & ids(first)
    assert {"prev", "first"} <= set(_link_rels(second.headers["Link"]))

    # one page of results carries no Link at all, as real sends none
    assert "Link" not in c.get(path, headers=gh_admin_h, params={"q": q, "per_page": 100}).headers


_INVALID_DIGIT = "Failed to deserialize query string: {}: invalid digit found in string"
_EMPTY = "Failed to deserialize query string: {}: cannot parse integer from empty string"
_TOO_LARGE = "Failed to deserialize query string: {}: number too large to fit in target type"
_DUPLICATE = "Failed to deserialize query string: duplicate field `{}`"
# Each row is one answer api.github.com gave on 2026-09-06 or 2026-09-07 to
# `/search/code?q=repo:psf/requests+def` with the query string below appended. The number is parsed
# as Rust parses a u32: an optional single `+` then ASCII digits, so an unencoded `+5` (which
# arrives as ` 5`), a `+` alone and `++5` are invalid digits where `%2B5` is a 200 (tested below).
_CODE_SEARCH_PAGE_REFUSALS = [
    ("per_page=abc", _INVALID_DIGIT.format("per_page")),
    ("per_page=-1", _INVALID_DIGIT.format("per_page")),
    ("per_page=1.5", _INVALID_DIGIT.format("per_page")),
    ("per_page=+5", _INVALID_DIGIT.format("per_page")),
    ("per_page=%2B", _INVALID_DIGIT.format("per_page")),
    ("per_page=%2B%2B5", _INVALID_DIGIT.format("per_page")),
    ("per_page=5abc", _INVALID_DIGIT.format("per_page")),
    ("per_page=1e2", _INVALID_DIGIT.format("per_page")),
    # digits that are not ASCII digits: Python's int() reads each of these as 1, real does not
    ("per_page=%D9%A1", _INVALID_DIGIT.format("per_page")),
    ("page=%D9%A1", _INVALID_DIGIT.format("page")),
    ("per_page=%EF%BC%91", _INVALID_DIGIT.format("per_page")),
    ("per_page=", _EMPTY.format("per_page")),
    ("per_page=4294967296", _TOO_LARGE.format("per_page")),
    ("per_page=99999999999999999999", _TOO_LARGE.format("per_page")),
    # 5000 digits: real's answer is still the too-large line, where Python's int() refuses to
    # convert a string that long at all
    ("per_page=" + "1" * 5000, _TOO_LARGE.format("per_page")),
    ("page=abc", _INVALID_DIGIT.format("page")),
    ("page=-1", _INVALID_DIGIT.format("page")),
    ("page=1.5", _INVALID_DIGIT.format("page")),
    ("page=", _EMPTY.format("page")),
    ("page=99999999999999999999", _TOO_LARGE.format("page")),
    # the first failure in query-string order is the one named
    ("page=abc&per_page=abc", _INVALID_DIGIT.format("page")),
    ("per_page=abc&page=abc", _INVALID_DIGIT.format("per_page")),
    # a repeated parameter is refused at its second occurrence, so order decides which line
    ("per_page=5&per_page=abc", _DUPLICATE.format("per_page")),
    ("per_page=abc&per_page=5", _INVALID_DIGIT.format("per_page")),
    # `q` repeated is the same deserializer's duplicate (the test's own `q` comes first), in
    # query-string order with the page failures; `sort` repeated is a 200 (tested below)
    ("q=x", _DUPLICATE.format("q")),
    ("q=x&per_page=abc", _DUPLICATE.format("q")),
    ("per_page=abc&q=x", _INVALID_DIGIT.format("per_page")),
    # a good page value beside an unknown or a bad other parameter is not what is refused
    ("per_page=abc&sort=abc", _INVALID_DIGIT.format("per_page")),
]


def test_github_code_search_refuses_an_unparseable_page_value_in_text_plain(
    gh_client, gh_admin_h, monkeypatch
):
    """Of the ten GitHub surfaces measured `/search/code` is the one that refuses a `page` /
    `per_page` it cannot parse, or a `q`, `page` or `per_page` given twice, and it refuses in a
    shape no other GitHub error has: 400, `text/plain; charset=utf-8`, no envelope, a Rust
    deserializer's own line. The other nine absorb the same values (see
    `test_github_tolerates_the_pagination_values_real_tolerates`), which this route did too, so a
    client's error path for the 400 was never reached against Backlot and `.json()` on it would
    have parsed where real's answer raises."""
    from backlot.routers import github as gh

    # one `code_search` call per row, past real's 10-a-minute cap: this checks parsing, not pacing
    monkeypatch.setattr(gh.get_settings(), "github_enforce_rate_limits", False)
    c, _ = gh_client
    answered = {}
    for qs, _ in _CODE_SEARCH_PAGE_REFUSALS:
        r = c.get(f"/github/search/code?q=extension:md&{qs}", headers=gh_admin_h)
        answered[qs] = (r.status_code, r.headers["content-type"], r.text)
        with pytest.raises(ValueError):
            r.json()
    assert answered == {
        qs: (400, "text/plain; charset=utf-8", body) for qs, body in _CODE_SEARCH_PAGE_REFUSALS
    }


def test_github_code_search_page_refusal_is_the_parse_and_comes_before_q(
    gh_client, gh_admin_h, monkeypatch
):
    """What is refused is the parse, not the range or the query: `0`, `01` and 4294967295 (the
    largest value real's unsigned 32-bit parameter holds) are each a 200, `01` served as 1, and so
    are an encoded `+` before the digits (`%2B5`, `page=%2B2`), 5000 leading zeros and `sort` given
    twice; a blank `q` beside `per_page=abc` is this 400 and not the blank-query 422, as is a blank
    `q` given twice; a bad `per_page` on `/search/issues` is still absorbed, and so is a repeated
    `q` there; and the OpenAPI slice still declares the parameter an integer, since the refusal is
    the route's and not the validator's (all measured 2026-09-06 and 2026-09-07).

    Eighteen `code_search` calls of its own (and two more against `search`), well past real's
    10-a-minute cap — this is the shape the enforcement switch exists for (see
    `Settings.github_enforce_rate_limits`): checking query parsing, not pacing."""
    from backlot.routers import github as gh

    monkeypatch.setattr(gh.get_settings(), "github_enforce_rate_limits", False)
    c, _ = gh_client
    full = c.get("/github/search/code?q=extension:md", headers=gh_admin_h).json()
    assert full["total_count"] >= 2
    for qs in (
        "per_page=0",
        "page=0",
        "per_page=4294967295",
        "page=01",
        "page=%2B1",
        "per_page=%2B100",
        "page=" + "0" * 5000,
        "per_page=" + "0" * 5000 + "100",
        "foo=abc&per_page=100",
        "sort=indexed&sort=indexed",
    ):
        r = c.get(f"/github/search/code?q=extension:md&{qs}", headers=gh_admin_h)
        assert r.status_code == 200, qs
        assert r.json() == full, qs
    for qs in ("per_page=01", "per_page=%2B1", "per_page=" + "0" * 5000 + "1"):
        one = c.get(f"/github/search/code?q=extension:md&{qs}", headers=gh_admin_h).json()
        assert one["total_count"] == full["total_count"] and len(one["items"]) == 1, qs
    two = c.get("/github/search/code?q=extension:md&per_page=1&page=%2B2", headers=gh_admin_h)
    assert two.json()["items"] == [full["items"][1]]
    r = c.get("/github/search/code?q=&per_page=abc", headers=gh_admin_h)
    assert (r.status_code, r.headers["content-type"]) == (400, "text/plain; charset=utf-8")
    assert r.text == _INVALID_DIGIT.format("per_page")
    r = c.get("/github/search/code?q=&q=", headers=gh_admin_h)
    assert (r.status_code, r.text) == (400, _DUPLICATE.format("q"))
    assert c.get("/github/search/code?q=", headers=gh_admin_h).status_code == 422
    assert (
        c.get("/github/search/issues?q=is:open&q=is:closed", headers=gh_admin_h).status_code == 200
    )
    assert (
        c.get("/github/search/issues?q=is:open&per_page=abc", headers=gh_admin_h).status_code == 200
    )
    spec = c.get("/openapi.json").json()["paths"]["/github/search/code"]["get"]
    for name in ("page", "per_page"):
        param = next(p for p in spec["parameters"] if p["name"] == name)
        assert {"type": "integer"} in param["schema"]["anyOf"], name


_CODE_CAP = {
    "message": "Cannot access beyond the first 1000 results",
    "documentation_url": "https://docs.github.com/rest/search/search#search-code",
    "status": "422",
}
_ISSUES_CAP = {
    "message": "Only the first 1000 search results are available",
    "documentation_url": "https://docs.github.com/v3/search/",
    "status": "422",
}
_SEARCH_TOO_LONG = {
    "message": "Validation Failed",
    "errors": [
        {
            "message": "The search is longer than 256 characters.",
            "resource": "Search",
            "field": "q",
            "code": "invalid",
        }
    ],
    "documentation_url": "https://docs.github.com/v3/search/",
    "status": "422",
}


_CODE_SEARCH_DEPTH = {
    # page * per_page against 1000, whatever the total (the fixture has four hits)
    "per_page=100&page=10": True,
    "per_page=100&page=11": False,
    "per_page=30&page=33": True,
    "per_page=30&page=34": False,
    "per_page=7&page=142": True,
    "per_page=7&page=143": False,
    "per_page=1&page=1000": True,
    "per_page=1&page=1001": False,
}


def test_github_code_search_refuses_a_page_reaching_past_the_first_1000_results(
    gh_client, gh_admin_h
):
    """Code search serves the first 1000 results and refuses a page that would reach past them,
    `page * per_page > 1000`, with a 422 of its own wording and its own route's anchor and no
    `errors` array; the total does not enter, so a four-hit search refuses page 34 at 30 a page
    after serving pages 1 to 33, the empty ones included (measured 2026-09-06 on api.github.com,
    44 hits and 294 million). Backlot served every page of every search."""
    c, _ = gh_client
    answered = {}
    for qs in _CODE_SEARCH_DEPTH:
        r = c.get(f"/github/search/code?q=extension:md&{qs}", headers=gh_admin_h)
        body = r.json()
        answered[qs] = (
            (r.status_code, body)
            if r.status_code == 422
            else (r.status_code, body["total_count"], body["items"])
        )
    assert answered == {
        qs: (200, 4, []) if ok else (422, _CODE_CAP) for qs, ok in _CODE_SEARCH_DEPTH.items()
    }


def test_github_code_search_answers_its_refusals_in_reals_order(gh_client, gh_admin_h, gh_org):
    """Measured 2026-09-06: no credential is the 401 before anything else, a page that will not
    parse is the text/plain 400 before a blank `q`, `q=` is the missing-q 422 before the depth, and
    the depth is refused before the `repo:` qualifier is read (`repo:psf/ghost-zz-9876` at page 11
    of 100 is the depth 422, where the same qualifier on page 1 is the empty `incomplete_results`
    200). A `q` of a space is refused at that depth before its parse-fatal 422 (see
    :func:`backlot.routers.github.search_code`)."""
    c, _ = gh_client
    assert c.get("/github/search/code?q=extension:md&per_page=abc&page=11").status_code == 401
    r = c.get("/github/search/code?q=extension:md&per_page=abc&page=11", headers=gh_admin_h)
    assert (r.status_code, r.headers["content-type"]) == (400, "text/plain; charset=utf-8")
    r = c.get("/github/search/code?q=&per_page=100&page=11", headers=gh_admin_h)
    assert r.status_code == 422 and r.json()["errors"][0]["field"] == "q"
    r = c.get("/github/search/code?q=+&per_page=100&page=11", headers=gh_admin_h)
    assert (r.status_code, r.json()) == (422, _CODE_CAP)
    ghost = f"/github/search/code?q=repo:{gh_org}/ghost-zz-9876+def"
    r = c.get(f"{ghost}&per_page=100&page=11", headers=gh_admin_h)
    assert (r.status_code, r.json()) == (422, _CODE_CAP)
    r = c.get(ghost, headers=gh_admin_h)
    assert r.status_code == 200 and r.json()["incomplete_results"] is True
    # the size APPLIED is what the depth is measured in: an unsent or zero size is served at 30 and
    # one over the cap at 100, real's numbers, so the boundary pages are real's (measured 2026-09-06)
    for qs, served in (
        ("page=33", True),
        ("page=34", False),
        ("per_page=0&page=33", True),
        ("per_page=101&page=10", True),
        ("per_page=101&page=11", False),
    ):
        r = c.get(f"/github/search/code?q=extension:md&{qs}", headers=gh_admin_h)
        assert r.status_code == (200 if served else 422), qs


_ISSUE_SEARCH_DEPTH = {
    # the page's START against 1000: a page straddling it is served in full
    "per_page=100&page=10": True,
    "per_page=100&page=11": False,
    "per_page=30&page=34": True,
    "per_page=30&page=35": False,
    "per_page=7&page=143": True,
    "per_page=7&page=144": False,
    "per_page=1&page=1000": True,
    "per_page=1&page=1001": False,
}


def test_github_issue_search_refuses_a_page_starting_past_the_first_1000_results(
    gh_client, gh_admin_h
):
    """Issue search draws the depth line elsewhere than code search: the page's first result
    against 1000, so at 30 a page, page 34 (results 991 to 1020) is served in full and page 35
    refused, at 7 a page, page 143 (995 to 1001) is served and 144 refused; the 422 is its own
    wording with the bare `/v3/search/` anchor, and an 846-result search refuses page 11 at 100 a
    page just the same after serving page 10 empty (measured 2026-09-06 on api.github.com,
    `/search/repositories` answering the same). Backlot served every page."""
    c, _ = gh_client
    answered = {}
    for qs in _ISSUE_SEARCH_DEPTH:
        r = c.get(f"/github/search/issues?q=is:open&{qs}", headers=gh_admin_h)
        answered[qs] = (r.status_code, r.json() if r.status_code == 422 else r.json()["items"])
    assert answered == {
        qs: (200, []) if ok else (422, _ISSUES_CAP) for qs, ok in _ISSUE_SEARCH_DEPTH.items()
    }


def test_github_issue_search_refuses_the_query_before_the_depth(gh_client, gh_admin_h, gh_org):
    """On `/search/issues` the blank-`q` and unsearchable-`repo:` 422s come before the depth's,
    the reverse of code search's order for the qualifier (measured 2026-09-06)."""
    c, _ = gh_client
    r = c.get("/github/search/issues?q=&per_page=100&page=11", headers=gh_admin_h)
    assert r.status_code == 422 and r.json()["errors"][0]["code"] == "missing"
    r = c.get(
        f"/github/search/issues?q=repo:{gh_org}/ghost-zz-9876&per_page=100&page=11",
        headers=gh_admin_h,
    )
    assert r.status_code == 422 and r.json()["errors"][0]["code"] == "invalid"
    # an unsent size is served at 30, real's default, so page 34 (results 991 to 1020) is the last
    # served and 35 the first refused, as on real (measured 2026-09-06)
    for page, served in ((34, True), (35, False)):
        r = c.get(f"/github/search/issues?q=is:open&page={page}", headers=gh_admin_h)
        assert r.status_code == (200 if served else 422), page


def test_github_issue_search_refuses_a_query_longer_than_256_characters(
    gh_client, gh_admin_h, gh_org
):
    """The free text of an issue search is bounded at 256 characters, counted as
    :func:`backlot.routers.github._search_counted_chars` records. The refusal is real's Validation
    Failed, `field` `q`, `code` `invalid`, and it comes before the unsearchable-`repo:` and the
    depth 422s. A semantic or hybrid search is bounded where it falls back to the lexical one."""
    sentence = (
        "ConnectionError raised by requests when the remote host closes the connection without a "
        "response while a streamed upload with chunked transfer encoding is still being sent and "
        "the retry adapter mounted on the session"
    )
    q = '"'
    table = {
        # one run counts as spelt: its quotes, and a 가 by the character rather than its 3 bytes
        "a" * 256: None,
        "a" * 257: _SEARCH_TOO_LONG,
        "가" * 256: None,
        q + "a" * 254 + q: None,
        q + "a" * 255 + q: _SEARCH_TOO_LONG,
        # two runs are joined by " & " and parenthesised, so a gap adds 3 to the count and the two
        # ends 2: a*100 b*151 counts 256 and b*152 257
        "a" * 100 + " " + "b" * 151: None,
        "a" * 100 + " " + "b" * 152: _SEARCH_TOO_LONG,
        # ...and from two runs on the quotes are not counted
        q + "a" * 50 + " " + "b" * 47 + q + " " + "c" * 153: None,
        q + "a" * 50 + " " + "b" * 47 + q + " " + "c" * 154: _SEARCH_TOO_LONG,
        # nor is a quote nothing closes
        q + "a" * 256: None,
        q + "a" * 257: _SEARCH_TOO_LONG,
        "a" * 100 + " " + q + "b" * 151: None,
        # beside an upper-case operator the text counts as it is spelt
        "a" * 100 + " OR " + "b" * 152: None,
        "a" * 100 + " OR " + "b" * 153: _SEARCH_TOO_LONG,
        "NOT " + "a" * 252: None,
        # a qualifier is not counted, applied here or not
        "a" * 256 + " label:bug": None,
        "a" * 256 + " created:>2001-01-01": None,
        "a" * 256 + " -review-requested:octocat": None,
        "a" * 256 + ' milestone:"next big one"': None,
        "a" * 256 + " title:x": _SEARCH_TOO_LONG,
        # ...and a key not in lower case is free text, so it is counted
        "LINKED:pr " + "a" * 256: _SEARCH_TOO_LONG,
        # the length is answered ahead of the unsearchable repo's
        f"repo:{gh_org}/ghost-zz-9876 " + "a" * 257: _SEARCH_TOO_LONG,
        # the sentence the measurement above is about: 34 words, 216 characters that count 284
        sentence: _SEARCH_TOO_LONG,
    }
    c, _ = gh_client
    answered = {}
    for query in table:
        r = c.get("/github/search/issues", headers=gh_admin_h, params={"q": query})
        answered[query] = (r.status_code, r.json() if r.status_code == 422 else None)
    assert answered == {
        query: (200, None) if want is None else (422, want) for query, want in table.items()
    }
    for search_type in ("semantic", "hybrid"):
        for query, status in (("is:issue " + "a" * 257, 200), ("a" * 257, 422)):
            params = {"q": query, "search_type": search_type}
            r = c.get("/github/search/issues", headers=gh_admin_h, params=params)
            assert r.status_code == status, params
    # and ahead of the depth's 422, which a page past the first 1000 results is
    r = c.get(
        "/github/search/issues",
        headers=gh_admin_h,
        params={"q": "a" * 257, "page": 11, "per_page": 100},
    )
    assert (r.status_code, r.json()) == (422, _SEARCH_TOO_LONG)


def test_github_code_search_neither_refuses_nor_echoes_the_api_version(gh_client, gh_admin_h):
    """Code search is served by a backend that does not read `X-GitHub-Api-Version`: a pinned
    `1999-01-01` or `garbage` is a 200 where every other route answers the version 400, a pinned
    `2026-03-10` is a 200, and no response from it, 200, 400 or 422, carries
    `X-GitHub-Api-Version-Selected` (measured 2026-09-06; `/search/issues` beside it 400s the bad
    version, see
    `test_github_unsupported_api_version_is_refused_ahead_of_a_missing_credential_and_the_owner`).
    Backlot refused the bad version and echoed the good one here as everywhere else."""
    c, _ = gh_client
    for pinned in ("1999-01-01", "garbage", "2026-03-10", None):
        h = {**gh_admin_h, **({"X-GitHub-Api-Version": pinned} if pinned else {})}
        r = c.get("/github/search/code?q=extension:md", headers=h)
        assert r.status_code == 200, pinned
        assert "X-GitHub-Api-Version-Selected" not in r.headers, pinned
    for qs, status in (("q=extension:md&per_page=abc", 400), ("q=", 422), ("q=x&page=34", 422)):
        r = c.get(f"/github/search/code?{qs}", headers=gh_admin_h)
        assert r.status_code == status and "X-GitHub-Api-Version-Selected" not in r.headers, qs
    # ...and the route beside it still does both
    r = c.get("/github/search/issues?q=is:open", headers=gh_admin_h)
    assert r.headers["X-GitHub-Api-Version-Selected"] == "2022-11-28"


def _rel_pages(link: str | None) -> list[tuple[str, int]]:
    """`Link` as `(rel, page)` pairs in header order, for asserting against real's."""
    from urllib.parse import parse_qs, urlparse

    out = []
    for part in (link or "").split(", "):
        url, rel = part.split("; rel=")
        out.append((rel.strip('"'), int(parse_qs(urlparse(url.strip("<>")).query)["page"][0])))
    return out


def test_github_search_link_headers_stop_at_the_first_1000_results():
    """Measured 2026-09-06 on api.github.com. An issue search of 2,813,432 results links last=10 at
    100 a page, 34 at 30 and 143 at 7, `ceil(1000 / per_page)` each time, and on that page carries
    `prev, first` alone as on any last page. A code search of 294,649,856 results links last=10,
    34, 143 and, at 1 a page, 1000 — and at 30 a page, page 33 links next=34 and last=34, a page the
    route refuses (`test_github_code_search_refuses_a_page_reaching_past_the_first_1000_results`):
    real's `last` names a page real does not serve, and so does this one."""
    from backlot.pagination import github_code_search_link_header, github_link_header

    def issues(page, per_page):
        return _rel_pages(
            github_link_header(
                "https://api.github.com/search/issues",
                {"q": "is:issue label:bug is:open"},
                page,
                per_page,
                2_813_432,
                per_page_param=str(per_page),
                max_page=-(-1000 // per_page),
            )
        )

    assert issues(1, 100) == [("next", 2), ("last", 10)]
    assert issues(9, 100) == [("prev", 8), ("next", 10), ("last", 10), ("first", 1)]
    assert issues(10, 100) == [("prev", 9), ("first", 1)]
    assert issues(1, 30) == [("next", 2), ("last", 34)]
    assert issues(33, 30) == [("prev", 32), ("next", 34), ("last", 34), ("first", 1)]
    assert issues(34, 30) == [("prev", 33), ("first", 1)]
    assert issues(1, 7) == [("next", 2), ("last", 143)]
    assert issues(143, 7) == [("prev", 142), ("first", 1)]
    # under the depth nothing changes: 846 results at 100 a page still end at 9
    small = github_link_header("u", {"q": "x"}, 1, 100, 846, per_page_param="100", max_page=10)
    assert _rel_pages(small) == [("next", 2), ("last", 9)]

    def code(page, per_page):
        return _rel_pages(
            github_code_search_link_header(
                "https://api.github.com/search/code", {"q": "def"}, page, per_page, 294_649_856
            )
        )

    assert code(1, 100) == [("next", 2), ("first", 1), ("last", 10)]
    assert code(1, 30) == [("next", 2), ("first", 1), ("last", 34)]
    assert code(1, 7) == [("next", 2), ("first", 1), ("last", 143)]
    assert code(1, 1) == [("next", 2), ("first", 1), ("last", 1000)]
    assert code(33, 30) == [("next", 34), ("prev", 32), ("first", 1), ("last", 34)]
    # 44 hits at 1 a page: last=44, under the depth
    small = github_code_search_link_header("u", {"q": "def"}, 1, 1, 44)
    assert _rel_pages(small) == [("next", 2), ("first", 1), ("last", 44)]


def test_github_search_routes_wire_the_depth_into_their_link_and_their_422(
    gh_client, gh_admin_h, monkeypatch
):
    """The fixture cannot hold a thousand results, so the depth is lowered to 2 to see that each
    route hands it to its Link builder and its 422: at 1 a page both searches link last=2 where the
    total would say 4, and page 3 is the route's own 422 (`test_github_search_link_headers_stop_at_
    the_first_1000_results` pins the builders' arithmetic at the real depth)."""
    from backlot import pagination

    c, _ = gh_client
    # the one name both the 422 and the Link read: the router holds no copy of the number
    monkeypatch.setattr(pagination, "GITHUB_SEARCH_RESULT_CAP", 2)
    for path, q, cap in (
        ("/github/search/code", "extension:md", _CODE_CAP),
        ("/github/search/issues", "is:open", _ISSUES_CAP),
    ):
        r = c.get(path, headers=gh_admin_h, params={"q": q, "per_page": 1})
        assert r.json()["total_count"] >= 3, path
        assert dict(_rel_pages(r.headers["Link"]))["last"] == 2, path
        r = c.get(path, headers=gh_admin_h, params={"q": q, "per_page": 1, "page": 3})
        assert (r.status_code, r.json()) == (422, cap), path


def test_github_code_search_paginates(gh_client, gh_admin_h):
    c, _ = gh_client

    def page(n):
        body = c.get(
            "/github/search/code",
            headers=gh_admin_h,
            params={"q": "extension:md", "page": n, "per_page": 2},
        ).json()
        return body["total_count"], [(i["repository"]["name"], i["path"]) for i in body["items"]]

    total, first = page(1)
    # three README.md (codebase, diffable, history-repo) + unicode-repo/docs/unicode.md
    assert total == 4
    _, second = page(2)
    assert len(first) == 2 and len(second) == 2
    assert not set(first) & set(second)


def test_github_a_files_snapshots_are_one_tree_entry_served_at_head(gh_client, gh_admin_h, gh_org):
    """A path the corpus states three times is ONE file in the tree and in a directory listing, and
    the version served is the newest.

    A file is addressed by (repo, path); the extra rows are that file's history. Listing a path
    once per snapshot would not be a git tree, and picking a snapshot by scan order (which is what
    an unordered lookup did) makes the served content arbitrary.
    """
    c, _ = gh_client
    tree = c.get(
        f"/github/repos/{gh_org}/history-repo/git/trees/main",
        headers=gh_admin_h,
        params={"recursive": "1"},
    ).json()
    blobs = [e for e in tree["tree"] if e["type"] == "blob"]
    # README.md and svc/rate.py each hold several snapshots; each is ONE entry
    assert sorted(e["path"] for e in blobs) == ["README.md", "svc/other.py", "svc/rate.py"]

    body = c.get(f"/github/repos/{gh_org}/history-repo/contents/svc", headers=gh_admin_h).json()
    assert sorted(e["path"] for e in body) == ["svc/other.py", "svc/rate.py"]

    raw = c.get(
        f"/github/repos/{gh_org}/history-repo/contents/svc/rate.py",
        headers={**gh_admin_h, "Accept": "application/vnd.github.raw"},
    )
    assert raw.text == "LIMIT = 3\n"  # newest by created, not whichever row was reached first


def test_github_contents_serves_a_snapshot_by_its_stated_ref(gh_client, gh_admin_h, gh_org):
    """`?ref=` reaches a snapshot the corpus named, which is the only way an older one is
    addressable by path.

    Two kinds of ref answer here, and they are not the same set the branch listing holds. A
    snapshot ref (`pr-1`) is a name the corpus gave one revision of a file — a ref without being a
    branch — and selects it. A branch selects HEAD, since Backlot keeps no per-ref tree (see
    `get_tree`), so `?ref=main` is the file as it stands.

    A ref that is neither is a 404, as on real (`?ref=totally-made-up` on psf/requests). Answering
    HEAD for it meant a client that misspelled a branch read the current file and could not tell.
    """
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/history-repo/contents/svc/rate.py"
    raw = {**gh_admin_h, "Accept": "application/vnd.github.raw"}
    assert c.get(url, headers=raw, params={"ref": "pr-1"}).text == "LIMIT = 1\n"
    assert c.get(url, headers=raw, params={"ref": "pr-3"}).text == "LIMIT = 3\n"
    assert c.get(url, headers=raw, params={"ref": "main"}).text == "LIMIT = 3\n"  # a branch -> HEAD
    # an EMPTY value is an absent one, as it is for `?protected=`: real answers
    # `contents/README.md?ref=` with the file (measured on psf/requests)
    assert c.get(url, headers=raw, params={"ref": ""}).text == "LIMIT = 3\n"
    assert (
        c.get(url, headers=gh_admin_h, params={"ref": "pr-2"}).status_code == 404
    )  # named by no one

    body = c.get(url, headers=gh_admin_h, params={"ref": "pr-1"}).json()
    assert body["path"] == "svc/rate.py"  # the file's address, not the snapshot's


def test_github_a_ref_selected_file_carries_the_ref_in_its_own_links(gh_client, gh_admin_h, gh_org):
    """A `?ref=` response has to round-trip: following its own `url` must return the same bytes.

    Real GitHub carries the ref in `url`, `_links.self`, `html_url` and `download_url`. Without it
    the body is the older snapshot while every link on it fetches HEAD — a client that follows
    `_links.self` to re-read the file it was just handed gets different content and the same `path`.
    """
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/history-repo/contents/svc/rate.py"
    body = c.get(url, headers=gh_admin_h, params={"ref": "pr-1"}).json()

    assert "ref=pr-1" in body["url"]
    assert "ref=pr-1" in body["_links"]["self"]
    assert "pr-1" in body["html_url"] and "pr-1" in body["download_url"]

    # the promise those links make, kept
    again = c.get(body["url"].split("testserver", 1)[1], headers=gh_admin_h).json()
    assert again["sha"] == body["sha"]
    assert again["content"] == body["content"]

    # HEAD carries the repository's default branch as ?ref=main in url and _links.self
    head = c.get(url, headers=gh_admin_h).json()
    assert head["url"].endswith("/contents/svc/rate.py?ref=main")
    assert head["_links"]["self"] == head["url"]
    assert head["html_url"].endswith("/blob/main/svc/rate.py")
    assert head["download_url"].endswith("/main/svc/rate.py")

    # a directory read at the ref lists the snapshot its entry's links serve
    svc = f"/github/repos/{gh_org}/history-repo/contents/svc"
    listed = c.get(svc, headers=gh_admin_h, params={"ref": "pr-1"}).json()
    entry = next(e for e in listed if e["name"] == "rate.py")
    assert entry["url"] == body["url"]
    assert (entry["sha"], entry["size"]) == (body["sha"], body["size"])

    # /readme serves the same underlying object, so it takes the ref too
    readme = f"/github/repos/{gh_org}/history-repo/readme"
    raw = {**gh_admin_h, "Accept": "application/vnd.github.raw"}
    assert "second" in c.get(readme, headers=raw).text  # HEAD
    assert "first" in c.get(readme, headers=raw, params={"ref": "pr-1"}).text


def test_github_contents_links_keep_slash_and_name_ref_on_files_and_dirs(tmp_path):
    """A file's links and a directory's entries name the ref read, or the default branch without
    one: see `_file_obj` and `_contents_child`."""
    records = [
        {
            "source_type": "github",
            "subtype": "repo",
            "repo": "slash-repo",
            "default_branch": "main",
            "branches": [{"name": "main"}, {"name": "release/2026-03"}],
            "tags": ["v2.32.3"],
        },
        {
            "source_type": "github",
            "subtype": "file",
            "doc_id": "file-readme",
            "repo": "slash-repo",
            "path": "README.md",
            "content": "# hello\n",
            "readers": ["ava@acme.com"],
        },
        {
            "source_type": "github",
            "subtype": "file",
            "doc_id": "file-nested",
            "repo": "slash-repo",
            "path": "docs/guide.md",
            "content": "guide\n",
            "readers": ["ava@acme.com"],
        },
    ]
    s = tiny_corpus(tmp_path, records)
    with client_for(s, reload=True) as c:
        h = {"Authorization": f"Bearer {s.admin_token}"}
        org = c.get("/_meta/users", headers=h).json()["org"]
        base = f"/github/repos/{org}/slash-repo/contents"

        # File read without ref -> ?ref=main
        f_default = c.get(f"{base}/README.md", headers=h).json()
        assert f_default["url"].endswith("/contents/README.md?ref=main")
        assert f_default["_links"]["self"] == f_default["url"]
        assert f_default["html_url"] == f"https://github.com/{org}/slash-repo/blob/main/README.md"
        assert f_default["_links"]["html"] == f_default["html_url"]
        assert (
            f_default["download_url"]
            == f"https://raw.githubusercontent.com/{org}/slash-repo/main/README.md"
        )

        # File read with slash ref -> slash kept unencoded everywhere
        f_slash = c.get(f"{base}/README.md", headers=h, params={"ref": "release/2026-03"}).json()
        assert "%2F" not in f_slash["url"]
        assert f_slash["url"].endswith("/contents/README.md?ref=release/2026-03")
        assert f_slash["_links"]["self"] == f_slash["url"]
        assert (
            f_slash["html_url"]
            == f"https://github.com/{org}/slash-repo/blob/release/2026-03/README.md"
        )
        assert f_slash["_links"]["html"] == f_slash["html_url"]
        assert (
            f_slash["download_url"]
            == f"https://raw.githubusercontent.com/{org}/slash-repo/release/2026-03/README.md"
        )

        # Directory listing without ref and with slash ref / tag ref
        for params, expected_ref in (
            ({}, "main"),
            ({"ref": "release/2026-03"}, "release/2026-03"),
            ({"ref": "v2.32.3"}, "v2.32.3"),
        ):
            entries = {e["name"]: e for e in c.get(base, headers=h, params=params).json()}
            readme = entries["README.md"]
            assert readme["url"].endswith(f"/contents/README.md?ref={expected_ref}")
            assert readme["_links"]["self"] == readme["url"]
            assert (
                readme["html_url"]
                == f"https://github.com/{org}/slash-repo/blob/{expected_ref}/README.md"
            )
            assert (
                readme["download_url"]
                == f"https://raw.githubusercontent.com/{org}/slash-repo/{expected_ref}/README.md"
            )
            docs = entries["docs"]
            assert docs["url"].endswith(f"/contents/docs?ref={expected_ref}")
            assert docs["_links"]["self"] == docs["url"]
            assert (
                docs["html_url"] == f"https://github.com/{org}/slash-repo/tree/{expected_ref}/docs"
            )
            assert docs["download_url"] is None


def test_github_every_snapshot_keeps_its_own_blob(gh_client, gh_admin_h, gh_org):
    """A blob sha is content-addressed, so each snapshot already has its own and stays fetchable
    even when it is not HEAD. Nothing about this route needed to change; it is pinned because it is
    the only route on which a superseded snapshot is reachable by id."""
    import hashlib

    c, _ = gh_client
    for content in ("LIMIT = 1\n", "LIMIT = 2\n", "LIMIT = 3\n"):
        sha = hashlib.sha1(content.encode()).hexdigest()
        got = c.get(
            f"/github/repos/{gh_org}/history-repo/git/blobs/{sha}",
            headers={**gh_admin_h, "Accept": "application/vnd.github.raw"},
        )
        assert got.status_code == 200, content
        assert got.text == content


def test_github_a_files_number_never_shadows_an_issue(gh_client, gh_admin_h, gh_org):
    """A file's number must never resolve as an issue or a pull. The hazard is real and pinned by
    the fixture: `gh-file-collide-88814` seeds to exactly `gh-issue-1`'s number.

    A file row DOES carry a number now. `github_items` holds two resources with different
    natural keys — an issue at (repo, number), a file at (repo, path) — and only one pair can be
    the PRIMARY KEY, so a file draws a number too rather than keeping a NULL that would leave it
    unaddressable. What protects the issue is the ASSIGNMENT ORDER, not an exclusion: every
    provided issue/PR number claims its spelling before anything probes, so a file can only ever
    take a number no issue asked for. Its number is never served — every route filters
    `kind='file'` — and (repo, path) is what a file is addressed by."""
    from backlot import store, synth

    c, settings = gh_client
    conn = store.connect_ro(settings.db_path)
    file_rows = conn.execute(
        "SELECT repo, number, path FROM github_items WHERE kind = 'file'"
    ).fetchall()
    assert len(file_rows) > 1
    # Every file has a number, and none of them is an issue's.
    assert all(r["number"] is not None for r in file_rows)
    issue_numbers = {
        (r["repo"], r["number"])
        for r in conn.execute(
            "SELECT repo, number FROM github_items WHERE kind IS NULL OR kind != 'file'"
        )
    }
    assert not issue_numbers & {(r["repo"], r["number"]) for r in file_rows}
    conn.close()

    # the real issue is still resolvable by number even though a file doc seeds onto it
    issue_num = synth.github_number("gh-issue-1")
    assert synth.github_number("gh-file-collide-88814") == issue_num  # sanity: collision is real
    r = c.get(f"/github/repos/{gh_org}/gateway/issues/{issue_num}", headers=gh_admin_h)
    assert r.status_code == 200
    assert r.json()["title"] == "Rate limiter drops bursts under 50ms"

    pr_num = synth.github_number("gh-pr-1")
    r2 = c.get(f"/github/repos/{gh_org}/gateway/pulls/{pr_num}", headers=gh_admin_h)
    assert r2.status_code == 200
    assert r2.json()["title"] == "Fix token-bucket refill off-by-one"


def test_github_size_is_utf8_byte_length(gh_client, gh_admin_h, gh_org):
    """Real GitHub's `size` is a UTF-8 byte count, not a character count -- must differ for a
    file whose content has multi-byte characters, across the tree, contents, and blob endpoints."""
    c, _ = gh_client
    content = "héllo wörld 世界\n"
    nbytes = len(content.encode())
    assert nbytes > len(content)  # sanity: the two would only coincidentally match otherwise

    tree = c.get(
        f"/github/repos/{gh_org}/unicode-repo/git/trees/main",
        headers=gh_admin_h,
        params={"recursive": "1"},
    ).json()
    entry = next(e for e in tree["tree"] if e["path"] == "docs/unicode.md")
    assert entry["size"] == nbytes

    body = c.get(
        f"/github/repos/{gh_org}/unicode-repo/contents/docs/unicode.md", headers=gh_admin_h
    ).json()
    assert body["size"] == nbytes

    sha = hashlib.sha1(content.encode()).hexdigest()
    blob = c.get(f"/github/repos/{gh_org}/unicode-repo/git/blobs/{sha}", headers=gh_admin_h).json()
    assert blob["size"] == nbytes


def test_github_file_acl_scoped(gh_client, gh_admin_h, gh_org, gh_user_tokens):
    c, _ = gh_client
    member_h = {"Authorization": f"Bearer {gh_user_tokens['hana@acme.com']}"}  # in 'people'
    nonmember_h = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}  # not in 'people'

    def has_secret(headers):
        body = c.get(
            f"/github/repos/{gh_org}/codebase/git/trees/main",
            headers=headers,
            params={"recursive": "1"},
        ).json()
        return any(e["path"] == "config/secret.yaml" for e in body["tree"])

    assert has_secret(gh_admin_h)
    assert has_secret(member_h)
    assert not has_secret(nonmember_h)

    secret = f"/github/repos/{gh_org}/codebase/contents/config/secret.yaml"
    assert c.get(secret, headers=member_h).status_code == 200
    assert c.get(secret, headers=nonmember_h).status_code == 404
    # ...and asking for the raw bytes is not a way around it
    raw = {"Accept": "application/vnd.github.raw"}
    assert c.get(secret, headers={**member_h, **raw}).status_code == 200
    assert c.get(secret, headers={**nonmember_h, **raw}).status_code == 404


@pytest.mark.parametrize(
    "caller,visible", [("admin", True), ("hana@acme.com", True), ("bob@acme.com", False)]
)
def test_github_object_contents_are_acl_scoped(
    gh_client, gh_admin_h, gh_org, gh_user_tokens, caller, visible
):
    c, _ = gh_client
    headers = (
        gh_admin_h if caller == "admin" else {"Authorization": f"Bearer {gh_user_tokens[caller]}"}
    )
    headers = {**headers, "Accept": "application/vnd.github.object"}
    repo = f"/github/repos/{gh_org}/codebase/contents"
    root = c.get(repo, headers=headers).json()
    assert ("config" in {entry["name"] for entry in root["entries"]}) is visible
    directory = c.get(repo + "/config", headers=headers)
    assert directory.status_code == (200 if visible else 404)
    if visible:
        assert [entry["name"] for entry in directory.json()["entries"]] == ["secret.yaml"]


# --- media-type negotiation: Accept: application/vnd.github.raw ----------

_MAIN_PY = "def main():\n    return 1\n"
_CODEBASE_README = "# codebase\n\nCore service source, browsable via the tree/contents API.\n"


_RAW_ACCEPT = [
    "application/vnd.github.raw",
    "application/vnd.github.v3.raw",
    "application/vnd.github.raw+json",
    # GitHub's own docs spelled it `application/vnd.github.VERSION.raw+json`; missing this one
    # meant a caller using it got the base64 envelope with a 200 and no way to tell
    "application/vnd.github.v3.raw+json",
    # spellings `backlot.routers.github._accept_types` reads as raw
    "Application/vnd.GitHub.V3.raw+JSON",
    "application/vnd.github.raw;q=0",
]


def test_github_raw_media_type_returns_the_bytes(gh_client, gh_admin_h, gh_org):
    """Every content endpoint, in every spelling of the header GitHub honours.

    The tell that it isn't happening is the byte count disagreeing with the `size` the tree reported
    for the same blob, so that is what these assert against rather than "some content came back".
    Real answers `git/blobs` with `text/plain` in each spelling (`_BLOB_RAW_TYPE`), and contents and
    readme with the raw type as the header spells it (`_representation_content_type`): the same
    bytes either way.
    """
    c, _ = gh_client
    sha = hashlib.sha1(_MAIN_PY.encode()).hexdigest()
    endpoints = {
        f"/github/repos/{gh_org}/codebase/git/blobs/{sha}": ("text/plain", _MAIN_PY),
        f"/github/repos/{gh_org}/codebase/contents/src/main.py": (None, _MAIN_PY),
        f"/github/repos/{gh_org}/codebase/readme": (None, _CODEBASE_README),
    }
    answered = {}
    for accept in _RAW_ACCEPT:
        for url in endpoints:
            r = c.get(url, headers={**gh_admin_h, "Accept": accept})
            answered[accept, url] = (
                r.status_code,
                r.headers["content-type"],
                r.text,
                len(r.content),
            )
    # `None` is the raw type as the header spells it
    assert answered == {
        (accept, url): (
            200,
            (ctype or accept.partition(";")[0]) + "; charset=utf-8",
            body,
            len(body.encode()),
        )
        for accept in _RAW_ACCEPT
        for url, (ctype, body) in endpoints.items()
    }
    # These four read `vnd` in any letter case (`_ANY_CASE_VND_ROUTES`).
    pulls = f"/github/repos/{gh_org}/gateway/pulls"
    contents = f"/github/repos/{gh_org}/codebase/contents"
    any_case = {
        url: c.get(url, headers={**gh_admin_h, "Accept": "application/VND.github.raw"})
        for url in (
            pulls,
            f"{pulls}/{synth.github_number('gh-pr-1')}",
            contents,
            f"{contents}/src/main.py",
        )
    }
    assert {url: r.status_code for url, r in any_case.items()} == dict.fromkeys(any_case, 200)
    assert any_case[f"{contents}/src/main.py"].text == _MAIN_PY


def test_github_raw_accept_leaves_the_json_envelope_alone(gh_client, gh_admin_h, gh_org):
    """Only a `raw` request changes shape: the default and an explicit `+json` still get the
    base64 envelope, and a DIRECTORY listing has no raw form so it stays a JSON array."""
    c, _ = gh_client
    for accept in (None, "application/vnd.github+json", "*/*", "application/vnd.github.RAW"):
        h = dict(gh_admin_h) if accept is None else {**gh_admin_h, "Accept": accept}
        body = c.get(f"/github/repos/{gh_org}/codebase/contents/src/main.py", headers=h).json()
        assert body["encoding"] == "base64"
        assert base64.b64decode(body["content"]).decode() == _MAIN_PY
    dirs = c.get(
        f"/github/repos/{gh_org}/codebase/contents/src",
        headers={**gh_admin_h, "Accept": "application/vnd.github.raw"},
    )
    assert isinstance(dirs.json(), list)


# A repo that exists only as a `subtype: repo` record, beside a repo with one readable document.
# `github.schema.json` says the record-only repo "stays visible to a scoped caller exactly when one of
# its documents is, and to the admin as soon as the record itself exists"; this is what pins it.
_GH_CONTAINER_ONLY_DOCS = [
    {"source_type": "github", "subtype": "repo", "repo": "pipeline"},
    {
        "source_type": "github",
        "doc_id": "gh-docs-1",
        "repo": "docs-site",
        "group": "engineering",
        "title": "Docs build is red",
        "content": "The nightly docs build fails on the API reference page.",
        "author_email": "ava@acme.com",
        "author_groups": ["engineering"],
        "visibility": "public",
        "state": "open",
    },
]


def test_github_a_container_only_repo_reaches_the_admin_and_no_scoped_caller(tmp_path):
    """The repo visibility checks ask "can this caller see anything in the repo?" with an existence
    read (`store.has_visible_document`) rather than by counting every document, which was #134's
    swap on the Jira side. The one thing the swap could have lost is the admin's view of a repo
    that holds no document at all: `has_visible_document` is False for it under every ACL, the
    admin's included, so the `ids is None` short-circuit in `_repo_visible` and `_visible_repos` is
    load-bearing here where it was a no-op on Jira, whose records cannot create an empty container.
    Each route that resolves a repo goes through `_require_repo`, so one of them stands for all."""
    from backlot.acl import Acl, Caller

    settings = build_corpus(tmp_path, _GH_CONTAINER_ONLY_DOCS)
    with client_for(settings, reload=True) as c:
        org = c.get("/_meta/users").json()["org"]
        tokens = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        admin = {"Authorization": f"Bearer {tokens['admin_token']}"}
        ava = {"Authorization": f"Bearer {tok(tokens, 'ava@acme.com')}"}

        def names(h, path):
            # sorted: the two listings order differently with nothing sent (see `_ORG_REPO_ORDERING`
            # and `_USER_REPO_ORDERING`), and the question here is who sees what, not in what order
            return sorted(r["name"] for r in c.get(path, headers=h).json())

        for listing in ("/github/user/repos", f"/github/orgs/{org}/repos"):
            assert names(admin, listing) == ["docs-site", "pipeline"], listing
            assert names(ava, listing) == ["docs-site"], listing
        got = {}
        for who, headers, repo, status in (
            ("admin", admin, "pipeline", 200),
            ("ava", ava, "pipeline", 404),
            ("ava", ava, "docs-site", 200),
        ):
            response = c.get(f"/github/repos/{org}/{repo}", headers=headers)
            got[who, repo] = response.status_code, response.headers.get("x-github-media-type")
        assert got == {
            ("admin", "pipeline"): (200, "github.v3; format=json"),
            ("ava", "pipeline"): (404, "github.v3; format=json"),
            ("ava", "docs-site"): (200, "github.v3; format=json"),
        }
        assert c.get(f"/github/repos/{org}/pipeline/issues", headers=admin).json() == []
        # the `repo:` qualifier on an issue search resolves the repo by the same rule: the admin
        # searches the empty repo and gets nothing, a scoped caller gets the 422 a repo they cannot
        # see shares with one that does not exist, so the record's existence is not confirmed
        r = c.get(f"/github/search/issues?q=repo:{org}/pipeline", headers=admin)
        assert (r.status_code, r.json()["total_count"]) == (200, 0)
        assert c.get(f"/github/search/issues?q=repo:{org}/pipeline", headers=ava).status_code == 422
        assert c.get(f"/github/search/issues?q=repo:{org}/nosuch", headers=ava).status_code == 422

        # ...and the existence read is why the short-circuit has to stay: on the container-only
        # repo it says False to everyone, while it agrees with the count wherever a document exists
        conn = store.connect_ro(settings.db_path)
        try:
            acl = Acl.load(settings.tokens_path, settings.admin_token, settings.org_name)
            scoped = acl.visible_ids(conn, Caller(email="ava@acme.com", is_admin=False))
            for ids in (None, scoped, set()):
                assert store.has_visible_document(conn, "github", "pipeline", ids) is False, ids
                assert store.has_visible_document(conn, "github", "docs-site", ids) is (
                    store.count_documents(conn, "github", "docs-site", ids) > 0
                ), ids
            assert store.has_visible_document(conn, "github", "docs-site", set()) is False
        finally:
            conn.close()


# --- GET /user/repos ------------------------------------------------------


def test_github_user_repos(gh_client, gh_admin_h, gh_user_tokens, gh_org):
    """The credential's own view of what it can reach: the same set `/orgs/{org}/repos` gives an
    admin, ACL-scoped per caller, and paginated."""
    c, _ = gh_client
    body = c.get("/github/user/repos", headers=gh_admin_h).json()
    org_repos = c.get(
        f"/github/orgs/{gh_org}/repos", headers=gh_admin_h, params={"per_page": 100}
    ).json()
    assert {x["name"] for x in body} == {x["name"] for x in org_repos}
    assert all(x["full_name"] == f"{gh_org}/{x['name']}" for x in body)

    # 'vault' holds one group-visible issue owned by 'people', which bob is not in
    bob_h = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}
    bob = {x["name"] for x in c.get("/github/user/repos", headers=bob_h).json()}
    assert "vault" in {x["name"] for x in body} and "vault" not in bob
    assert bob < {x["name"] for x in body}
    # a token inside `Basic`, as the password or as the user, is that token's caller and sees what
    # it sees (see `backlot.auth.github_credential`)
    every = {x["name"] for x in body}
    for token, names in ((gh_user_tokens["admin"], every), (gh_user_tokens["bob@acme.com"], bob)):
        for pair in (f"x:{token}", f"{token}:x-oauth-basic"):
            basic = {"Authorization": "Basic " + base64.b64encode(pair.encode()).decode()}
            assert {x["name"] for x in c.get("/github/user/repos", headers=basic).json()} == names

    # ...and the repo's own routes agree with the listing. A repo every one of whose documents is
    # hidden from this caller is one they must not be able to confirm the existence of, so "does
    # this repo exist" is answered against the CALLER's view, not the corpus's.
    for path in (
        "",
        "/issues",
        "/pulls",
        "/readme",
        "/git/trees/main",
        "/git/ref/heads/main",
        "/branches",
        "/branches?protected=f",
        "/branches?protected=False",
        "/branches/main",
        "/tags",
        "/commits/main",
        "/contents",
        "/collaborators",
        "/teams",
    ):
        assert c.get(f"/github/repos/{gh_org}/vault{path}", headers=bob_h).status_code == 404, path
        expected = 404 if path == "/readme" else 200  # vault has no README file
        assert (
            c.get(f"/github/repos/{gh_org}/vault{path}", headers=gh_admin_h).status_code == expected
        )

    page = c.get("/github/user/repos", headers=gh_admin_h, params={"per_page": 1, "page": 1})
    assert len(page.json()) == 1 and 'rel="next"' in page.headers.get("Link", "")


def test_github_repo_carries_a_url_template_for_each_resource_it_serves(
    gh_client, gh_admin_h, gh_org
):
    """An SDK completes a repository lazily by expanding these templates — PyGithub does it for the
    example this repo ships — so a repo object without them makes the client assemble URLs itself,
    which is the thing hypermedia is for. All derivable from owner/repo; no stored data.

    Values, not just keys: a template whose placeholder is wrong (`{sha}` where real says `{/sha}`)
    expands to a URL that 404s, which is the same dead end as omitting the field.

    THE RULE IS "a template iff the resource": real serves 42 of these and Backlot has routes for a
    third of them, so the rest stay absent rather than inviting a client to follow a link into a 404.
    A key set that lies about what can be fetched is worse for the caller than a short one — and the
    caller can tell the difference, which is the whole point of hypermedia. Adding a route later
    means adding its template here."""
    c, _ = gh_client
    repo = c.get(f"/github/repos/{gh_org}/gateway", headers=gh_admin_h).json()
    api = f"/github/repos/{gh_org}/gateway"
    for field, expected in {
        "pulls_url": f"{api}/pulls{{/number}}",
        "issues_url": f"{api}/issues{{/number}}",
        "issue_comment_url": f"{api}/issues/comments{{/number}}",
        "contents_url": f"{api}/contents/{{+path}}",
        "blobs_url": f"{api}/git/blobs{{/sha}}",
        "trees_url": f"{api}/git/trees{{/sha}}",
        "branches_url": f"{api}/branches{{/branch}}",
        "tags_url": f"{api}/tags",
        "commits_url": f"{api}/commits{{/sha}}",
        "statuses_url": f"{api}/statuses/{{sha}}",
        "collaborators_url": f"{api}/collaborators{{/collaborator}}",
        "teams_url": f"{api}/teams",
    }.items():
        assert repo[field].endswith(expected), f"{field}: {repo[field]}"
    # the git-protocol URLs name github.com, not Backlot, so they promise it nothing
    assert repo["clone_url"] == f"https://github.com/{gh_org}/gateway.git"
    assert repo["ssh_url"] == f"git@github.com:{gh_org}/gateway.git"
    assert repo["git_url"] == f"git://github.com/{gh_org}/gateway.git"
    assert repo["svn_url"] == f"https://github.com/{gh_org}/gateway"
    # real serves these; Backlot has no such route, so it does not advertise one
    unserved = {
        "archive_url",
        "assignees_url",
        "comments_url",
        "compare_url",
        "contributors_url",
        "deployments_url",
        "downloads_url",
        "events_url",
        "forks_url",
        "git_commits_url",
        "git_refs_url",  # Backlot serves `/git/ref/{ref}`, not real's plural `/git/refs{/sha}`
        "git_tags_url",
        "hooks_url",
        "issue_events_url",
        "keys_url",
        "labels_url",
        "languages_url",
        "merges_url",
        "milestones_url",
        "notifications_url",
        "releases_url",
        "stargazers_url",
        "subscribers_url",
        "subscription_url",
    }
    assert not unserved & set(repo), sorted(unserved & set(repo))
    # nothing invented either: the engagement counters real serves are absent, not made up
    assert not {"stargazers_count", "forks", "watchers", "language", "topics"} & set(repo)


def test_github_pull_sub_resources_the_new_links_point_at(gh_client, gh_admin_h, gh_org):
    """`_links.commits`/`statuses` name resources a client is invited to follow, so the routes have
    to exist — an emitted URL that 404s is a worse deal for the caller than an absent field.

    `commits` is the one commit the pull object already claims; `statuses` is empty because Backlot
    has no CI, which is what real answers for a sha nobody reported a status on."""
    c, _ = gh_client
    from backlot import synth

    num = synth.github_number("gh-pr-1")
    base = f"/github/repos/{gh_org}/gateway"
    pull = c.get(f"{base}/pulls/{num}", headers=gh_admin_h).json()
    commits = c.get(f"{base}/pulls/{num}/commits", headers=gh_admin_h).json()
    assert len(commits) == pull["commits"] == 1
    # the pull's head IS that commit, so the sha a client follows here is the one it already has
    assert commits[0]["sha"] == pull["head"]["sha"]
    assert commits[0]["author"]["login"] == pull["user"]["login"]
    assert commits[0]["commit"]["message"] == pull["title"]
    # `commit.author` is a git author (name/email/date), which is not the GitHub user object
    assert set(commits[0]["commit"]["author"]) == {"name", "email", "date"}
    assert commits[0]["commit"]["author"]["date"] == pull["created_at"]
    statuses = c.get(f"{base}/statuses/{pull['head']['sha']}", headers=gh_admin_h)
    assert statuses.status_code == 200 and statuses.json() == []


# --- GET /repos/{o}/{r}/git/ref/{ref} -------------------------------------


def test_github_git_ref_resolves_a_ref_to_a_commit(gh_client, gh_admin_h, gh_org):
    """Resolving a branch to a commit sha, including one whose name contains a slash — the whole
    point of this route over `/branches/{branch}`, which cannot carry that in one path segment.

    `diffable`, because the slashed branch has to be a branch the repo HAS: a pull of this repo
    heads `chore/rename`, which is why the listing holds it.
    """
    c, _ = gh_client
    base = f"/github/repos/{gh_org}/diffable"
    r = c.get(f"{base}/git/ref/heads/main", headers=gh_admin_h)
    assert r.status_code == 200
    body = r.json()
    assert body["ref"] == "refs/heads/main" and body["object"]["type"] == "commit"
    branch = c.get(f"{base}/branches/main", headers=gh_admin_h).json()
    assert body["object"]["sha"] == branch["commit"]["sha"]  # the two must agree

    slashed = c.get(f"{base}/git/ref/heads/chore/rename", headers=gh_admin_h).json()
    assert slashed["ref"] == "refs/heads/chore/rename"
    # the sha it hands back is usable as a git/trees ref, which is what a pinning client does next
    tree = c.get(f"{base}/git/trees/{slashed['object']['sha']}", headers=gh_admin_h)
    assert tree.status_code == 200

    # `refs/heads/main` is the FULLY-QUALIFIED spelling, and this route does not take it: real
    # answers 404 with the get-a-reference endpoint's own body (measured on psf/requests —
    # `{"message": "Not Found", "documentation_url": ".../git/refs#get-a-reference"}`, a missing
    # ref rather than a missing route). Accepting it let a client that sends the git spelling pass
    # here and 404 in production. The ref this route ANSWERS with is still fully qualified, which
    # is what the assertions above pin.
    assert c.get(f"{base}/git/ref/refs/heads/main", headers=gh_admin_h).status_code == 404

    unknown = c.get(f"/github/repos/{gh_org}/no-such-repo/git/ref/heads/main", headers=gh_admin_h)
    assert unknown.status_code == 404


# --- owner validation -----------------------------------------------------


def test_github_validates_the_owner_segment(gh_client, gh_admin_h, gh_org):
    """Real GitHub 404s on a wrong owner; echoing it back lets a client's owner-handling bug pass
    here and fail in production. Case-insensitive, as GitHub logins are, and the `{org}` segment
    is held to the same rule."""
    c, _ = gh_client
    for path in (
        "",
        "/issues",
        "/pulls",
        "/readme",
        "/contents/README.md",
        "/git/trees/main",
        "/branches",
        "/branches/main",
        "/tags",
        "/collaborators",
    ):
        r = c.get(f"/github/repos/not-the-owner/codebase{path}", headers=gh_admin_h)
        assert r.status_code == 404, f"wrong owner accepted at {path!r}"
        ok = c.get(f"/github/repos/{gh_org}/codebase{path}", headers=gh_admin_h)
        assert ok.status_code == 200, f"right owner rejected at {path!r}"

    assert c.get(f"/github/repos/{gh_org.upper()}/codebase", headers=gh_admin_h).status_code == 200
    assert c.get("/github/orgs/not-the-org", headers=gh_admin_h).status_code == 404
    assert c.get("/github/orgs/not-the-org/repos", headers=gh_admin_h).status_code == 404


def test_github_answers_the_corpus_spelling_whatever_case_was_asked_for(
    gh_client, gh_admin_h, gh_org, gh_user_tokens
):
    """A url Backlot answers names the org and the repo as the corpus spells them, not as the
    caller typed them — and a repo asked for in another case resolves rather than 404ing.

    Real normalizes both segments and 404s neither: `GET /repos/PSF/REQUESTS` answers
    `name: requests`, `full_name: psf/requests` and every url, template and git url lowercase,
    `/orgs/PSF` answers `login: psf` and `url: .../orgs/psf`, and an issue item's `url`,
    `repository_url` and `html_url` are lowercase too — measured on api.github.com 2026-09-03,
    200 each with no redirect, so the normalization is in the body rather than in a `Location`.
    Echoing the caller's spelling gives one resource two identities: a client keying a cache on the
    url it got back stores both, and `/orgs/ACME` and `/orgs/acme` reported different `id`s, since
    the id is synthesized from the name it was asked with.

    Resolving the repo case-insensitively must not widen what a scoped token sees, which is the
    last two assertions: the name is canonicalized before the visibility check, never instead of
    it.
    """
    c, _ = gh_client
    shout, shout_repo = gh_org.upper(), "CODEBASE"
    assert shout != gh_org, "this asserts nothing unless the org has a case to get wrong"

    def shouted(body):
        """Every string in the response carrying a spelling the corpus does not use."""
        if isinstance(body, dict):
            return [u for v in body.values() for u in shouted(v)]
        if isinstance(body, list):
            return [u for v in body for u in shouted(v)]
        if not isinstance(body, str):
            return []
        return [body] if shout in body or shout_repo in body else []

    for path in ("", "/branches/main", "/issues", "/pulls", "/readme", "/tags", "/collaborators"):
        r = c.get(f"/github/repos/{shout}/{shout_repo}{path}", headers=gh_admin_h)
        assert r.status_code == 200, path
        assert shouted(r.json()) == [], f"{path} echoed the caller's: {shouted(r.json())}"

    base = f"/github/repos/{shout}/{shout_repo}"
    branch = c.get(f"{base}/branches/main", headers=gh_admin_h).json()
    assert branch["_links"]["self"].endswith(f"/repos/{gh_org}/codebase/branches/main")
    assert branch["_links"]["html"] == f"https://github.com/{gh_org}/codebase/tree/main"
    assert branch["protection_url"] == f"{branch['_links']['self']}/protection"
    assert f"/repos/{gh_org}/codebase/" in branch["commit"]["url"]

    repo = c.get(base, headers=gh_admin_h).json()
    assert repo["name"] == "codebase" and repo["full_name"] == f"{gh_org}/codebase"
    assert repo["html_url"] == f"https://github.com/{gh_org}/codebase"
    assert repo["owner"]["login"] == gh_org
    # the same object either spelling reaches it by, ids and templates included
    assert repo == c.get(f"/github/repos/{gh_org}/codebase", headers=gh_admin_h).json()

    # `/orgs/{org}` is held to the same rule, and the synthesized `id` is the sharp end of it:
    # derived from the name, it forked into two values for one org.
    org = c.get(f"/github/orgs/{shout}", headers=gh_admin_h).json()
    assert org == c.get(f"/github/orgs/{gh_org}", headers=gh_admin_h).json()
    assert org["login"] == gh_org and org["html_url"] == f"https://github.com/{gh_org}"
    assert org["url"].endswith(f"/orgs/{gh_org}") and org["repos_url"].endswith("/repos")

    # A `repo:` qualifier resolves the same way, on both search routes: real answers the same
    # 4,173 for `repo:PSF/Requests is:issue` as for the lowercase spelling, with `repository_url`
    # canonical (measured 2026-09-04). A qualifier that resolved in only one case would read as
    # "that repo has no matches" rather than as a spelling this server would not take.
    for route, named in (("issues", "gateway"), ("code", "codebase")):
        url = f"/github/search/{route}"
        loud = c.get(url, headers=gh_admin_h, params={"q": f"repo:{named.upper()}"})
        quiet = c.get(url, headers=gh_admin_h, params={"q": f"repo:{named}"})
        assert loud.status_code == 200 and quiet.json()["total_count"] > 0, route
        assert loud.json() == quiet.json(), route

    # 'vault' is invisible to bob, in whatever case he asks for it
    bob = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}
    assert c.get(f"/github/repos/{gh_org}/VAULT", headers=bob).status_code == 404
    assert c.get(f"/github/repos/{gh_org}/VAULT", headers=gh_admin_h).status_code == 200


def test_github_a_repo_qualifier_naming_nothing_is_refused_rather_than_widened(
    gh_client, gh_admin_h, gh_org, gh_user_tokens
):
    """A `repo:` that resolves to no repository is real's 422 on `/search/issues`, not the whole
    corpus's issues — and `incomplete_results` on `/search/code`, not a silent zero.

    Measured on api.github.com on 2026-09-04. `search/issues?q=repo:psf/ghost-zz-9876` and
    `repo:someone-else-zz/requests` both answer 422 with `code: "invalid"` and "The listed users and
    repositories cannot be searched…", which is also the answer for a repository the token cannot
    see — so the body never says which of the two it was, and neither does this. The refusal is for
    a qualifier that resolves to NOTHING: `repo:psf/requests repo:psf/ghost-zz-9876 timeout` is a
    200 answering psf/requests' 846 items.

    `search/code` answers those same queries 200 with `total_count: 0` and
    `incomplete_results: true`, and `false` for the mix — the one field its answer differs in.
    """
    c, _ = gh_client
    issues, code = "/github/search/issues", "/github/search/code"

    def ask(path, q, headers=gh_admin_h):
        r = c.get(path, headers=headers, params={"q": q})
        return r.status_code, r.json()

    assert ask(issues, "repo:gateway")[1]["total_count"] > 0  # a name that resolves still narrows

    for q in (
        "repo:ghost",
        f"repo:{gh_org}/ghost",
        "repo:someone-else/gateway",
        f"repo:{gh_org}/gateway\tthe",
        f"repo:{gh_org}/gateway\nthe",
        f"repo:{gh_org}/gateway\xa0the",
        # a tab after a word that only looks like a qualifier starts the `repo:`
        "refill:tick\trepo:ghost",
        "LABEL:Bug\trepo:ghost",
    ):
        status, body = ask(issues, q)
        assert status == 422, q
        assert body["errors"][0]["code"] == "invalid" and body["errors"][0]["field"] == "q"
        assert body["errors"][0]["message"].startswith("The listed users and repositories")
        assert body["documentation_url"] == "https://docs.github.com/v3/search/"
    # an upper-case key is free text rather than a `repo:` qualifier, so it is not refused
    assert ask(issues, "REPO:ghost")[0] == 200
    # one that resolves beside one that does not is not refused
    assert ask(issues, "repo:gateway repo:ghost")[1]["total_count"] > 0

    # a repository the caller cannot see answers the refusal too, so the 422 does not confirm it
    bob = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}
    assert ask(issues, "repo:vault", bob)[0] == 422
    assert ask(issues, "repo:vault")[0] == 200

    for q in ("repo:ghost line", "repo:someone-else/codebase line"):
        status, body = ask(code, q)
        assert (status, body["total_count"], body["incomplete_results"]) == (200, 0, True), q
    assert ask(code, "repo:codebase repo:ghost line")[1]["incomplete_results"] is False
    assert ask(code, "repo:vault line", bob)[1]["incomplete_results"] is True


# --- X-GitHub-Api-Version negotiation -----------------------------------------
#
# The two versions real GitHub currently supports, and the only field-level difference between them
# on this surface. Both were read off api.github.com rather than the docs: `2026-03-10` drops
# `assignee` (issues and pulls, superseded by `assignees`) and `merge_commit_sha` (pulls).


@pytest.mark.parametrize(
    "pinned, serves_removed_fields",
    [(None, True), ("", True), ("2022-11-28", True), ("2026-03-10", False)],
    ids=[
        "unpinned-defaults-to-2022-11-28",
        "empty-defaults-to-2022-11-28",
        "2022-11-28",
        "2026-03-10",
    ],
)
def test_github_api_version_selects_the_payload(
    gh_client, gh_admin_h, gh_org, pinned, serves_removed_fields
):
    """The header picks which body shape is served, and every response says which it chose.

    Accepting the header and ignoring it is worse than not supporting it: a client that pins a
    version gets a payload from another one with no way to tell. Unpinned is `2022-11-28`, which is
    what real GitHub defaults an unpinned request to."""
    c, _ = gh_client
    from backlot import synth

    h = {**gh_admin_h, **({"X-GitHub-Api-Version": pinned} if pinned is not None else {})}
    num = synth.github_number("gh-pr-1")
    base = f"/github/repos/{gh_org}/gateway"
    for path, removed in (
        (f"{base}/pulls/{num}", ("assignee", "merge_commit_sha")),
        (f"{base}/issues/{num}", ("assignee",)),
    ):
        r = c.get(path, headers=h)
        assert r.status_code == 200, path
        assert r.headers["X-GitHub-Api-Version-Selected"] == (pinned or "2022-11-28")
        for field in removed:
            assert (field in r.json()) is serves_removed_fields, f"{path}: {field}"
    # the listings serve the same shape as the single-object routes they page over, bar the twelve
    # members a pull has and a listing row does not, under both versions (see _PULL_ONLY_MEMBERS)
    listing = c.get(f"{base}/pulls", headers=h, params={"state": "all"}).json()
    assert listing and all(("assignee" in p) is serves_removed_fields for p in listing)
    pull = c.get(f"{base}/pulls/{listing[0]['number']}", headers=h).json()
    assert LISTING_OMITS <= set(pull)
    assert all(LISTING_OMITS.isdisjoint(p) for p in listing)


def test_github_json_carries_the_charset_real_sends_except_on_code_search(
    gh_client, gh_admin_h, gh_org
):
    """Real answers `application/json; charset=utf-8` on every GitHub JSON response measured
    (2026-09-06: nine 200s, one of them with no credential, a 404, a 422, the version 400 and a 401)
    and `application/json` on
    `/search/code`, whose backend is not the rest of the API's, on its 200 and its 422s alike; the
    401 on that path is the gateway's and carries the charset (2026-09-07), as does the answer to a
    wrong method. Backlot answered FastAPI's bare `application/json` everywhere, so a client or a
    recorded fixture comparing the header as a string agreed with real on code search alone. The
    other media types this router answers are not JSON and are not touched."""
    c, _ = gh_client
    from backlot import synth

    utf8, bare = "application/json; charset=utf-8", "application/json"
    pr = synth.github_number("gh-pr-1")
    repo_id = c.get(f"/github/repos/{gh_org}/gateway", headers=gh_admin_h).json()["id"]
    cells = [
        (f"/github/repos/{gh_org}/gateway/issues?per_page=1", gh_admin_h, 200, utf8),
        (f"/github/repos/{gh_org}/gateway", gh_admin_h, 200, utf8),
        (f"/github/orgs/{gh_org}", gh_admin_h, 200, utf8),
        ("/github/user/repos?per_page=1", gh_admin_h, 200, utf8),
        ("/github/search/issues?q=is:open&per_page=1", gh_admin_h, 200, utf8),
        (f"/github/repos/{gh_org}/ghost-zz-9876", gh_admin_h, 404, utf8),
        ("/github/search/issues?q=", gh_admin_h, 422, utf8),
        (
            f"/github/repos/{gh_org}/gateway",
            {**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"},
            400,
            utf8,
        ),
        ("/github/user/repos", {}, 401, utf8),
        ("/github/user/repos", {"Authorization": "Bearer nope"}, 401, utf8),
        # the same repository asked for by id, which the middleware rewrites onto the login path
        (f"/github/repositories/{repo_id}", gh_admin_h, 200, utf8),
        # code search: the one route where real sends no charset, on the statuses its own backend
        # answers, the 200 and the 422s
        ("/github/search/code?q=extension:md", gh_admin_h, 200, bare),
        ("/github/search/code?q=", gh_admin_h, 422, bare),
        ("/github/search/code?q=extension:md&per_page=1&page=1001", gh_admin_h, 422, bare),
        # ...while the 401 on the same path is the gateway's, charset and all
        ("/github/search/code?q=extension:md", {}, 401, utf8),
        ("/github/search/code?q=extension:md", {"Authorization": "Bearer nope"}, 401, utf8),
        # and its parse 400 is text, as before
        (
            "/github/search/code?q=extension:md&per_page=abc",
            gh_admin_h,
            400,
            "text/plain; charset=utf-8",
        ),
        # non-JSON answers on this router keep their own types
        (
            f"/github/repos/{gh_org}/gateway/pulls/{pr}",
            {**gh_admin_h, "Accept": "application/vnd.github.diff"},
            200,
            "application/vnd.github.diff; charset=utf-8",
        ),
    ]
    for path, headers, status, ctype in cells:
        r = c.get(path, headers=headers)
        assert (r.status_code, r.headers["content-type"]) == (status, ctype), path
    # a wrong method is Starlette's 405 (real answers a 404 there, see `errors.github.http_body`),
    # and it is the gateway's kind of answer on code search too: the charset stays
    for path in ("/github/search/code?q=extension:md", f"/github/repos/{gh_org}/gateway"):
        r = c.post(path, headers=gh_admin_h)
        assert (r.status_code, r.headers["content-type"]) == (405, utf8), path
    # the OpenAPI document still keys the JSON body as `application/json`, as real's spec does: the
    # charset is on the wire, not in the contract `backlot diff` compares
    op = c.get("/openapi.json").json()["paths"]["/github/repos/{owner}/{repo}/issues"]["get"]
    assert list(op["responses"]["200"]["content"]) == ["application/json"]
    # ...and a JSON response outside `/github` is untouched by THIS rule: the app's own routes stay
    # bare, and another vendor's answer is that vendor's own — Jira's charset is spelled differently
    # from GitHub's (see `errors.atlassian.json_media_type`), so agreeing with it here would be a leak
    assert c.get("/openapi.json").headers["content-type"] == bare
    server_info = c.get("/atlassian/rest/api/2/serverInfo", headers=gh_admin_h)
    assert (server_info.status_code, server_info.headers["content-type"]) == (
        200,
        "application/json;charset=UTF-8",
    )


def test_github_media_type_header_names_the_representation_accept_selects(
    gh_client, gh_admin_h, gh_org, monkeypatch
):
    # the requests whose answers `media_type_header` and `put_a_request_id_on_github_answers`
    # (``backlot.main``) record, and `/health`, outside `/github`
    c, _ = gh_client
    from backlot import synth
    from backlot.routers import github

    # Exercise representation selection without spending an anonymous caller's 60-request window.
    monkeypatch.setattr(github.get_settings(), "github_enforce_rate_limits", False)
    default = "github.v3; format=json"
    issue = f"/github/repos/{gh_org}/gateway/issues/{synth.github_number('gh-pr-1')}"
    media = {
        None: default,
        "*/*": default,
        "*/*;q=0": default,
        "application/vnd.github+json": default,
        "application/vnd.github.v3+json": default,
        "application/json": "github.v3",
        "application/json;q=0": "github.v3",
        "application/*": "github.v3",
        "text/*": "github.v3",
        "Application/JSON": "github.v3",
        "APPLICATION/*": "github.v3",
        "TEXT/*": "github.v3",
        "application/vnd.github": "github.v3",
        "application/vnd.github.v3": "github.v3",
        "application/vnd.github.v4+json": "github.v4; format=json",
        "application/vnd.github.v2+json": "github.v3; param=v2; format=json",
        "application/vnd.github.v5+json": "github.v3; param=v5; format=json",
        "application/vnd.github.V3+json": "github.v3; param=V3; format=json",
        **{
            f"application/vnd.github.{name}": f"github.v3; param={name}"
            for name in ("raw", "sha", "html", "diff", "nope")
        },
        **{
            f"application/vnd.github.{name}+json": f"github.v3; param={name}; format=json"
            for name in ("full", "text", "html", "object", "squirrel-girl-preview")
        },
        "application/vnd.github.v3.raw": "github.v3; param=raw",
        "application/vnd.github.v3.raw+json": "github.v3; param=raw; format=json",
        "application/vnd.github.v4.raw": "github.v4; param=raw",
        # several members, read in the order `_ordered_accept` gives them
        "application/json, application/json": "github.v3",
        "application/json, text/html": "github.v3",
        "text/html, application/json": "unknown, github.v3",
        "application/xml, application/json": "unknown, github.v3",
        "text/html, application/xml, application/json": "unknown, github.v3",
        "application/xml, text/html, application/json": "unknown, github.v3",
        "text/html;q=0.5, application/json": "github.v3",
        "text/html, */*": "unknown, github.v3",
        "*/*, text/html": "unknown, github.v3",
        "*/*, application/json": "github.v3",
        "application/json, */*": "github.v3",
        "text/*, application/json": "github.v3",
        "application/json, application/*": "github.v3",
        "application/vnd.github+json, */*": default,
        "*/*, application/vnd.github+json": default,
        "application/json, application/vnd.github.v3+json": "github.v3",
        "application/json, application/vnd.github.v4+json": "github.v3",
        "application/*, application/vnd.github.v4+json": "github.v4; format=json",
        "application/vnd.github.raw, application/json": "github.v3; param=raw",
        "application/vnd.github.raw;q=0.5, application/json": "github.v3; param=raw",
        "application/json;q=0.5, application/vnd.github.raw": "github.v3; param=raw",
        "application/vnd.github.raw, text/html": "github.v3; param=raw",
        "application/vnd.github.raw, application/xml": "github.v3; param=raw",
        "text/html, application/vnd.github.raw": "unknown, github.v3; param=raw",
        "application/json, text/html, application/vnd.github.raw": "github.v3; param=raw",
        "text/html, application/json, application/vnd.github.raw": "unknown, github.v3; param=raw",
        "text/html, application/xml, application/vnd.github.raw, application/json": (
            "unknown, github.v3; param=raw"
        ),
        "*/*, application/vnd.github.raw": "github.v3; param=raw",
        "application/vnd.github.raw, application/vnd.github.diff": "github.v3; param=raw.diff",
        "application/vnd.github.diff, application/vnd.github.raw": "github.v3; param=diff.raw",
        "application/vnd.github.diff;q=0.5, application/vnd.github.raw": (
            "github.v3; param=raw.diff"
        ),
        "application/vnd.github.v3+json, application/vnd.github.raw": (
            "github.v3; param=raw; format=json"
        ),
        "application/vnd.github.v4+json, application/vnd.github.raw": (
            "github.v4; param=raw; format=json"
        ),
        "application/vnd.github.raw, application/vnd.github.v4+json": "github.v3; param=raw",
    }
    rows = [("GET", issue, accept, gh_admin_h, 200, want) for accept, want in media.items()]
    rows += [
        ("GET", f"/github/repos/{gh_org}/codebase{rest}", None, gh_admin_h, 200, default)
        for rest in ("", "/issues?per_page=1", "/tags?per_page=1", "/contents/README.md")
    ]
    # The unmatched JSON 404s measured in `put_a_request_id_on_github_answers` (backlot.main).
    # The broader Accept, credential and method cross-product checks the local rule; it does not
    # attribute every combination to a vendor measurement.
    unmatched = (
        "/github/nosuchroute",
        "/github/nosuchroute/a/b",
        f"/github/repos/{gh_org}/codebase/nosuch",
        f"/github/repos/{gh_org}/codebase/nosuch/",
        f"/github/repos/{gh_org}/codebase/",
    )
    rows += [
        (method, path, accept, headers, 404, default)
        for path in unmatched
        for method in ("GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS")
        for accept in (None, "application/vnd.github.raw")
        for headers in (gh_admin_h, {"Authorization": "Bearer nope"}, {})
    ]
    rows += [
        ("GET", path, accept, headers, 404, default)
        for path in unmatched
        for accept in (*media, "application/xml", "text/html", "bogus/type", "")
        for headers in (gh_admin_h, {"Authorization": "Bearer nope"}, {})
    ]
    rows += [
        ("GET", "/github/rate_limit/y", "application/vnd.github.raw", gh_admin_h, 404, default),
        *[
            ("GET", path, accept, gh_admin_h, 404, want)
            for path in (
                f"/github/repos/{gh_org}/codebase/issues/99999999",
                f"/github/repos/{gh_org}/ghost-zz-9876",
            )
            for accept, want in (
                ("application/vnd.github.raw", "github.v3; param=raw"),
                ("application/json", "github.v3"),
            )
        ],
        (
            "GET",
            f"/github/repos/{gh_org}/codebase/readme",
            "application/vnd.github.raw",
            gh_admin_h,
            200,
            "github.v3; param=raw",
        ),
        ("GET", "/github/search/issues?q=is:open", None, gh_admin_h, 200, default),
        ("GET", "/github/search/issues", None, gh_admin_h, 422, default),
        ("GET", "/github/rate_limit", None, gh_admin_h, 200, default),
        ("GET", f"/github/repos/{gh_org}/ghost-zz-9876", None, gh_admin_h, 404, default),
        (
            "GET",
            f"/github/repos/{gh_org}/codebase",
            None,
            {**gh_admin_h, "X-GitHub-Api-Version": "2099-01-01"},
            400,
            default,
        ),
        *[
            (
                "GET",
                f"/github/repos/{gh_org}/codebase",
                accept,
                {"Authorization": "Bearer nope"},
                401,
                default,
            )
            for accept in ("application/xml", "text/html")
        ],
        ("GET", "/github/search/code?q=extension:md", None, gh_admin_h, 200, None),
        ("GET", "/github/search/code?q=extension:md", "application/xml", gh_admin_h, 200, None),
        ("GET", f"/github/repos/{gh_org}/codebase%zz", None, {}, 400, default),
        # the answers marked `github_no_media_type` (``backlot.main``)
        ("GET", f"/github/repos/{gh_org}/codebase?q=%zz", None, gh_admin_h, 400, None),
        ("GET", f"/github/repos/{gh_org}/codebase?q=%zz", None, {}, 400, None),
        ("GET", "/github/rate_limit/x", None, {}, 404, None),
        ("HEAD", "/github/rate_limit", None, {}, 404, None),
        ("POST", "/github/rate_limit", None, {}, 404, None),
        # OPTIONS has no representation header, and real's 204 is not this server's 405
        ("OPTIONS", f"/github/repos/{gh_org}/codebase", None, gh_admin_h, 405, None),
        ("GET", "/health", None, {}, 200, None),
        # Local namespace controls: a similar prefix and other sources are outside GitHub.
        ("GET", "/githubish", None, {}, 404, None),
        ("GET", "/githubish/path", None, {}, 404, None),
        ("GET", "/githubish/nosuchroute", None, {}, 404, None),
        ("GET", "/github", None, {}, 404, default),
        ("GET", "/github/search/code/nosuch", None, {}, 404, default),
        ("GET", "/github-other/nosuchroute", None, {}, 404, None),
        ("GET", "/slack/api/nosuchroute", None, {}, 200, None),
        ("GET", "/notion/nosuchroute", None, {}, 400, None),
    ]
    # The refusal precedes the version and the missing credential, but not a bad credential.
    # Its route coverage, case distinctions and exact envelope are measured in `_unwritable_accept`.
    repo = f"/github/repos/{gh_org}/codebase"
    pull = f"/github/repos/{gh_org}/gateway/pulls/{synth.github_number('gh-pr-1')}"
    blob = f"{repo}/git/blobs/{hashlib.sha1(_MAIN_PY.encode()).hexdigest()}"
    refused_paths = (
        repo,
        issue,
        f"{repo}/issues",
        f"{repo}/contents",
        f"{repo}/contents/README.md",
        f"{repo}/readme",
        blob,
        pull,
        f"{pull}/files",
        f"/github/repos/{gh_org}/gateway/pulls",
        f"{repo}/branches",
        f"/github/orgs/{gh_org}/repos",
        f"/github/orgs/{gh_org}",
        "/github/rate_limit",
        "/github/search/issues?q=is:open",
        "/github/user/repos",
        "/github/zen",
        f"{repo}/issues/99999999",
        f"/github/repos/{gh_org}/ghost-zz-9876",
    )
    rows += [("GET", path, "application/xml", gh_admin_h, 415, "unknown") for path in refused_paths]
    rows += [
        ("HEAD", path, "application/xml", gh_admin_h, 415, "unknown")
        for path in (
            repo,
            f"{repo}/branches",
            f"{repo}/contents/README.md",
            "/github/zen",
            "/github/rate_limit",
        )
    ]
    rows += [
        ("GET", repo, accept, gh_admin_h, 415, "unknown")
        for accept in (
            "text/html",
            "text/plain",
            "image/png",
            "TEXT/HTML",
            "text/html;q=0.5",
            "text/html, application/xml",
            "text/html, foo",
            "application/vnd.api+json",
            "application/VND.github+json",
        )
    ]
    rows += [
        (
            "GET",
            repo,
            "text/html",
            {**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"},
            415,
            "unknown",
        ),
        ("GET", repo, "text/html", {}, 415, "unknown"),
        ("GET", "/github/user/repos", "text/html", {}, 415, "unknown"),
        ("GET", "/github/zen", "text/html", {}, 415, "unknown"),
        ("GET", "/github/zen", "application/xml", {"Authorization": "Bearer nope"}, 401, default),
        ("GET", repo, "application/json;q=0, text/html", gh_admin_h, 200, "unknown, github.v3"),
        ("GET", pull, "application/VND.github.patch", gh_admin_h, 415, "unknown"),
        ("GET", "/github/rate_limit", "application/VND.github+json", gh_admin_h, 415, "unknown"),
        ("GET", f"{repo}/readme", "application/VND.github.raw", gh_admin_h, 415, "unknown"),
        ("GET", blob, "APPLICATION/VND.GITHUB.RAW", gh_admin_h, 415, "unknown"),
        (
            "GET",
            f"{repo}/contents",
            "text/html, application/json",
            gh_admin_h,
            200,
            "unknown, github.v3",
        ),
        ("GET", repo, ("text/html", "application/xml"), gh_admin_h, 415, "unknown"),
        ("GET", repo, ("text/html", "application/json"), gh_admin_h, 200, "unknown, github.v3"),
    ]
    for accept in ("foo", "*/json"):
        assert c.get(repo, headers={**gh_admin_h, "Accept": accept}).status_code == 200, accept
    got, expected = {}, {}
    for i, (method, path, accept, headers, status, want) in enumerate(rows):
        accepts = (accept,) if isinstance(accept, str) else accept or ()
        request = c.build_request(
            method, path, headers=[*headers.items(), *(("Accept", value) for value in accepts)]
        )
        if accept is None:
            request.headers.pop("accept", None)
        elif isinstance(accept, tuple):
            assert request.headers.get_list("accept") == list(accept)
        response = c.send(request)
        if path == "/github/rate_limit/x":
            assert response.text == "404 Not Found"
            assert response.headers["content-type"] == "text/plain; charset=utf-8"
        if path in unmatched:
            assert response.headers.get("x-github-request-id")
            assert (
                response.content == b""
                if method == "HEAD"
                else response.json()["message"] == "Not Found"
            ), (method, path, accept, response.status_code, response.text)
        if status == 415:
            assert (
                response.status_code,
                response.content and response.json(),
                response.headers.get("content-type"),
                response.headers.get("x-github-api-version-selected"),
                response.headers.get("vary"),
            ) == (
                415,
                b""
                if method == "HEAD"
                else {
                    "message": (
                        f"Unsupported 'Accept' header: "
                        f"'{', '.join(accepts)}'. Must accept 'application/json'."
                    ),
                    "documentation_url": "https://docs.github.com/v3/media",
                    "status": "415",
                },
                "application/json; charset=utf-8",
                None,
                "Accept-Encoding, Accept, X-Requested-With",
            ), (path, accept)
        got[i] = response.status_code, response.headers.get("x-github-media-type")
        expected[i] = status, want
    assert got == expected, (
        f"{sum(got[i] != expected[i] for i in got)} of {len(rows)} HTTP rows differ"
    )
    # A 204 and a 304 carry none either, sent through the middleware itself so that the rows do not
    # depend on which routes answer with them.
    import asyncio

    from starlette.requests import Request
    from starlette.responses import Response

    from backlot.main import put_a_request_id_on_github_answers

    repo = f"/github/repos/{gh_org}/codebase"

    async def headers_for(status):
        async def answer(_):
            return Response(status_code=status)

        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": repo,
                "raw_path": repo.encode(),
                "scheme": "http",
                "server": ("testserver", 80),
                "headers": [],
                "query_string": b"",
            }
        )
        response = await put_a_request_id_on_github_answers(request, answer)
        return response.status_code, response.headers.get("x-github-media-type")

    assert {status: asyncio.run(headers_for(status)) for status in (204, 304)} == {
        204: (204, None),
        304: (304, None),
    }


def test_github_unsupported_api_version_is_refused_ahead_of_a_missing_credential_and_the_owner(
    gh_client, gh_org
):
    """An unsupported version is a malformed request, so real answers it before a MISSING
    credential and before the owner a path names — verified against api.github.com, which 400s a
    bad version on a nonexistent repo with no credentials at all. Running this check after either
    one would report a client's version typo as 401 or 404 and send them looking in the wrong place.
    A credential that arrived and failed to resolve is a narrower case still ahead of this one
    (measured 2026-09-15, see `test_github_401_says_which_credential_failed`).

    The missing-credential half is only visible on a route real refuses an anonymous caller, since
    it serves the public ones 200: on `/user/repos` real answers the version's 400 where a supported
    version is `Requires authentication` (see `_validate_bad_credential`). Teams, collaborators,
    branch protection and code search refuse that caller ahead of the version instead
    (`test_github_teams_collaborators_protection_and_code_search_refuse_no_credential_first`).

    The gateway sends no `Selected` echo on this 400; the pull and contents backend answer their
    own (``test_github_version_error_depends_on_endpoint_and_representation``). A 404 does carry
    the selected version."""
    c, _ = gh_client
    bad = {"X-GitHub-Api-Version": "1999-01-01"}
    r = c.get(f"/github/repos/{gh_org}/gateway/issues/1", headers=bad)
    assert r.status_code == 400
    body = r.json()
    assert body["message"] == "Bad Request" and body["status"] == "400"
    assert '"1999-01-01"' in body["errors"] and "is not a supported version" in body["errors"]
    assert '"2026-03-10" (most recent) and "2022-11-28"' in body["errors"]
    assert "X-GitHub-Api-Version-Selected" not in r.headers
    # no credentials, and an owner Backlot does not serve: still the version's 400
    assert c.get("/github/repos/nope/nope/pulls/1", headers=bad).status_code == 400
    assert c.get("/github/search/issues", headers=bad, params={"q": "x"}).status_code == 400
    # the version's 400 ahead of the missing credential's own 401, on the route that refuses one
    assert c.get("/github/user/repos", headers=bad).status_code == 400
    unversioned = c.get("/github/user/repos")
    assert unversioned.status_code == 401
    assert unversioned.json()["message"] == "Requires authentication"


@pytest.mark.parametrize(
    "path, accept, backend, backend_on_head",
    [
        ("pulls/1", None, True, False),
        ("pulls/1", "*/*", True, False),
        ("pulls/1", "application/json", True, False),
        ("pulls/1", "application/vnd.github+json", True, False),
        ("pulls/1", "application/vnd.github.v3+json", True, False),
        ("pulls/1", "application/vnd.github.raw+json", True, False),
        ("pulls/1", "application/vnd.github.full+json", True, False),
        *[
            ("pulls/1", f"application/vnd.github.{media}", False, False)
            for media in ("diff", "v3.diff", "diff+json", "patch", "v3.patch", "patch+json")
        ],
        ("pulls/1", "application/vnd.github.diff, application/json", False, False),
        ("pulls/1", "application/json, application/vnd.github.diff", False, False),
        ("pulls/1", ("application/json", "application/vnd.github.diff"), False, False),
        ("pulls/1", "application/vnd.github.v3.diff+json", False, False),
        ("pulls/1", "application/vnd.github.DIFF", True, False),
        ("pulls/1", "Application/vnd.github.diff", False, False),
        ("pulls/1", "application/vnd.github.diff;q=0", True, False),
        ("pulls/1", "application/vnd.github.patch;q=0", False, False),
        ("pulls/1", "*/*;q=0.9, application/vnd.github.diff;q=0.5", False, False),
        ("pulls/1", "*/*;q=0.9, application/vnd.github.patch;q=0.5", False, False),
        ("pulls/1", "application/vnd.github.sha", True, False),
        *[
            (path, accept, True, True)
            for path in ("contents", "contents/README.md?ref=main")
            for accept in (
                None,
                "*/*",
                "application/json",
                "application/vnd.github+json",
                "application/vnd.github.raw",
                "application/vnd.github.v3.raw",
                "application/vnd.github.html",
                "application/vnd.github.object",
                "application/vnd.github.diff",
            )
        ],
        ("readme", None, False, False),
        ("readme/docs", None, False, False),
        ("git/blobs/nope", None, False, False),
        ("pulls/1/reviews", None, False, False),
    ],
)
def test_github_version_error_depends_on_endpoint_and_representation(
    gh_client, gh_admin_h, gh_org, path, accept, backend, backend_on_head
):
    """Which of the two 400s an unsupported version draws, by route, Accept (a tuple is sent as
    that many headers) and GET or HEAD (``backlot.routers.github._validate_api_version``)."""
    c, _ = gh_client
    url = f"/github/repos/{gh_org}/gateway/{path}"
    accepts = [accept] if isinstance(accept, str) else list(accept or ())
    for pinned in ("1999-01-01", "garbage", "2022-11-29"):
        headers = [*gh_admin_h.items(), ("X-GitHub-Api-Version", pinned)]
        headers += [("Accept", value) for value in accepts]
        head = c.head(url, headers=headers)
        assert head.status_code == 400 and head.content == b""
        assert (head.headers.get("X-GitHub-Api-Version-Selected") == "") is backend_on_head
        response = c.get(url, headers=headers)
        assert response.status_code == 400
        if backend:
            assert response.json() == {
                "message": (
                    f'The version you specified in the "X-GitHub-Api-Version" request header, '
                    f'"{pinned}", is not a supported version. The following versions are currently '
                    'supported: "2026-03-10" (most recent), and "2022-11-28".'
                )
            }
            assert response.headers["X-GitHub-Api-Version-Selected"] == ""
            assert response.content.endswith(b"\n")
        else:
            assert response.json()["message"] == "Bad Request"
            assert "errors" in response.json()
            assert "X-GitHub-Api-Version-Selected" not in response.headers


@pytest.mark.parametrize("path", ["pulls/1", "contents", "contents/no-such-path"])
def test_github_backend_version_error_order(gh_client, path):
    """Where the backend's 400 falls against a repository that does not exist and against the
    credential (``backlot.routers.github._validate_api_version``)."""
    c, _ = gh_client
    url = f"/github/repos/no-such-owner/no-such-repo/{path}"
    headers = {"X-GitHub-Api-Version": "garbage"}
    response = c.get(url, headers=headers)
    assert response.status_code == 400
    assert set(response.json()) == {"message"}
    assert response.headers["X-GitHub-Api-Version-Selected"] == ""
    response = c.get(url, headers={**headers, "Authorization": "Bearer nope"})
    assert response.status_code == 401
    assert response.json()["message"] == "Bad credentials"
    assert "X-GitHub-Api-Version-Selected" not in response.headers


#: Real's 414 pages for a request line and for a target too long for it.
_LINE_PAGE_414 = (
    b"<html>\r\n<head><title>414 Request-URI Too Large</title></head>\r\n<body>\r\n"
    b"<center><h1>414 Request-URI Too Large</h1></center>\r\n<hr><center>nginx</center>\r\n"
    b"</body>\r\n</html>\r\n"
)
_TARGET_JSON_414 = (
    b'{"message": "We received a Request-URL that is too long from your client."}\r\n'
)

#: A request whose `{pad}` is filled with `1`s to ``length`` characters after `/github`, counted on
#: the path as real counts it (:func:`_as_real_counts_a_path`) or on the target as sent; who sends
#: it; and the answer: a status, or one of :data:`_THE_414S`
#: (``backlot.routers.github._refuse_a_long_line_or_path``,
#: ``backlot.main.answer_a_github_request_target_past_its_bound``).
_LONG_TARGET_ROWS = [
    ("GET", "/repos/{org}/gateway/issues/{pad}", "path", 4_096, "admin", 404),
    ("GET", "/repos/{org}/gateway/issues/{pad}", "path", 4_097, "admin", "path"),
    *(
        ("GET", "/repos/{org}/gateway/issues/" + escape * 100 + "{pad}", "path", n, "admin", a)
        for escape in ("%31", "%7e", "%20", "%25", "%C3%A9", "%c3%a9", "%2F", "%2f")
        for n, a in ((4_096, 404), (4_097, "path"))
    ),
    ("GET", "/repos/{org}/{pad}", "path", 4_097, "admin", "path"),
    ("GET", "/repositories/{pad}", "path", 4_414, "admin", "path"),
    ("GET", "/organizations/{pad}", "path", 4_415, "admin", "path"),
    ("GET", "/repos/{org}/gateway/pulls/{pad}", "path", 4_097, "admin", 404),
    ("GET", "/repos/{org}/gateway/contents/{pad}", "path", 4_097, "admin", 404),
    ("GET", "/repos/{org}/gateway/issues/{pad}", "path", 8_180, "admin", "line"),
    ("GET", "/repos/{org}/gateway/issues/{pad}", "target", 8_177, "admin", "path"),
    ("GET", "/repos/{org}/gateway?x={pad}", "target", 8_177, "admin", 200),
    ("GET", "/repos/{org}/gateway?x={pad}", "target", 8_178, "admin", "line"),
    ("HEAD", "/repos/{org}/gateway?x={pad}", "target", 8_176, "admin", 200),
    ("HEAD", "/repos/{org}/gateway?x={pad}", "target", 8_177, "admin", "line"),
    ("GET", "/repos/{org}/gateway?x={pad}", "target", 8_191, "admin", "line"),
    ("GET", "/repos/{org}/gateway?x={pad}", "target", 8_192, "admin", "json"),
    ("HEAD", "/repos/{org}/gateway?x={pad}", "target", 8_192, "admin", "json"),
    ("POST", "/repos/{org}/gateway?x={pad}", "target", 8_192, "admin", "json"),
    ("GET", "/repos/{org}/gateway/pulls/1?x={pad}", "target", 8_191, "admin", 404),
    ("GET", "/repos/{org}/gateway/contents?x={pad}", "target", 8_191, "admin", 200),
    ("GET", "/repos/{org}/gateway/contents/{pad}", "target", 8_191, "admin", 404),
    ("GET", "/repos/{org}/gateway/contents/{pad}", "target", 8_192, "admin", "json"),
    ("GET", "/nope?x={pad}", "target", 8_191, "admin", 404),
    ("GET", "/nope?x={pad}", "target", 8_192, "admin", "json"),
    ("GET", "/search/code?q=a&x={pad}", "target", 8_173, "admin", 200),
    ("GET", "/search/code?q=a&x={pad}", "target", 8_174, "admin", "json"),
    ("GET", "/repos/{org}/gateway?x={pad}", "target", 8_180, "a bad token", 401),
    ("GET", "/repos/{org}/gateway?x={pad}", "target", 8_192, "a bad token", "json"),
    ("GET", "/repos/{org}/gateway?x={pad}", "target", 8_180, "an unsupported version", "line"),
    ("GET", "/repos/{org}/gateway/issues/{pad}", "path", 4_097, "an unsupported version", "path"),
    ("GET", "/repos/{org}/{pad}/collaborators", "path", 4_097, "no credential", 401),
    ("GET", "/repos/{org}/gateway/collaborators?x={pad}", "target", 8_180, "no credential", 401),
    ("GET", "/repos/{org}/gateway/issues/{pad}", "path", 4_097, "no credential", "path"),
    # `/rate_limit` with no credential is not refused for its query's length
    # (`backlot.main._github_rate_limit_front`); with a credential, on `/RATE_LIMIT` or
    # `/rate%5Flimit`, or with a path of 8,192 bytes, the 414 stands
    ("GET", "/rate_limit?a={pad}", "target", 8_180, "no credential", 200),
    ("GET", "/rate_limit?a={pad}", "target", 8_192, "no credential", 200),
    ("GET", "/rate_limit?a={pad}", "target", 16_384, "no credential", 200),
    ("GET", "/rate_limit?a={pad}", "target", 32_768, "no credential", 200),
    ("GET", "/rate_limit?a={pad}", "target", 8_192, "a bad token", "json"),
    ("GET", "/rate%5Flimit?a={pad}", "target", 8_192, "no credential", "json"),
    ("GET", "/RATE_LIMIT?a={pad}", "target", 8_192, "no credential", "json"),
    ("GET", "/rate_limit/{pad}", "target", 8_192, "no credential", "json"),
    ("GET", "/rate_limitx{pad}", "target", 8_192, "no credential", "json"),
    ("GET", "/rate_limit/?a={pad}", "target", 8_192, "no credential", 404),
    ("GET", "/rate_limitx?a={pad}", "target", 8_192, "no credential", 404),
    ("GET", "/rate_limit%2F?a={pad}", "target", 8_192, "no credential", 404),
    ("HEAD", "/rate_limit", "target", 11, "no credential", 404),
    ("HEAD", "/rate_limit?a={pad}", "target", 8_192, "no credential", 404),
    ("POST", "/rate_limit?a={pad}", "target", 8_192, "no credential", 404),
    ("HEAD", "/rate_limit/{pad}", "target", 8_192, "no credential", "json"),
    ("POST", "/rate_limit/{pad}", "target", 8_192, "no credential", "json"),
]


def _as_real_counts_a_path(target: str) -> int:
    """The length of ``target``'s path as real's path 414 counts it
    (``backlot.routers.github._refuse_a_long_line_or_path``)."""
    path = target.partition("?")[0]
    unreserved = string.ascii_letters + string.digits + "-._~"
    return len(
        re.sub(
            r"%([0-9A-Fa-f]{2})", lambda m: "x" if chr(int(m[1], 16)) in unreserved else m[0], path
        )
    )


#: Each of real's three 414s: its body, its `Content-Type`, and whether it carries the
#: `x-ratelimit-*` headers and an `x-github-request-id`.
_THE_414S = {
    "path": (b"", None, True),
    "line": (_LINE_PAGE_414, "text/html", True),
    "json": (_TARGET_JSON_414, "application/json; charset=utf-8", False),
}


def test_github_a_long_path_or_target_is_answered_as_real_answers_it(gh_client, gh_admin_h, gh_org):
    c, _ = gh_client
    senders = {
        "admin": gh_admin_h,
        "a bad token": {"Authorization": "Bearer nope"},
        "an unsupported version": {**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"},
        "no credential": {},
    }
    got, expected = {}, {}
    for method, target, counted, length, sender, answer in _LONG_TARGET_ROWS:
        row = f"{method} {_short(target)} {counted} {length} {sender}"
        target = target.replace("{org}", gh_org)
        filled = target.replace("{pad}", "")
        have = _as_real_counts_a_path(filled) if counted == "path" else len(filled)
        target = target.replace("{pad}", "1" * (length - have))
        r = c.request(method, f"/github{target}", headers=senders[sender])
        if isinstance(answer, int):
            got[row], expected[row] = r.status_code, answer
            continue
        body, media_type, carries = _THE_414S[answer]
        got[row] = (
            r.status_code,
            r.headers.get("content-type"),
            r.content,
            r.headers["content-length"],
            "x-ratelimit-limit" in r.headers,
            "x-github-request-id" in r.headers,
        )
        sent = b"" if method == "HEAD" else body
        expected[row] = (414, media_type, sent, str(len(body)), carries, carries)
    assert got == expected


def _short(target: str) -> str:
    """``target`` with an escape sent many times in a row written once, with the count."""
    return re.sub(
        r"((?:%[0-9A-Fa-f]{2})+?)\1+", lambda m: f"{m[1]}*{len(m[0]) // len(m[1])}", target
    )


def _sent_raw(client, path: str, headers: dict[str, bytes]):
    """A GET on ``path`` with each header's bytes as they are, which ``tests._helpers.sent_as``
    says why the TestClient does not."""
    import asyncio

    import httpx

    async def send():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as raw:
            return await raw.get(path, headers=headers)

    return asyncio.run(send())


#: The characters past ASCII that Go's `unicode.IsSpace` holds, each of which real's backend trims
#: from a version and its gateway does not (``backlot.routers.github._read_api_version`` has the
#: measurement).
_GO_SPACE_PAST_ASCII = (
    "\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029"
    "\u202f\u205f\u3000"
)

#: Each version sent, as bytes, and the value real's gateway and backend named in their 400s, as
#: the bytes of each JSON (``backlot.routers.github._read_api_version`` and ``_go_quoted`` have the
#: measurements).
_VERSIONS_NAMED = [
    (
        b'<a>&"b"\\c',
        b'\\"<a>&\\"b\\"\\\\c\\"',
        b'\\"\\u003ca\\u003e\\u0026\\\\\\"b\\\\\\"\\\\\\\\c\\"',
    ),
    (b"a\tb", b'\\"a\\tb\\"', b'\\"a\\\\tb\\"'),
    (b"a\x80b", b'\\"a\xef\xbf\xbdb\\"', b'\\"a\\\\x80b\\"'),
    (b"a\xffb", b'\\"a\xef\xbf\xbdb\\"', b'\\"a\\\\xffb\\"'),
    (b"a\xc3b", b'\\"a\xef\xbf\xbdb\\"', b'\\"a\\\\xc3b\\"'),
    (b"a\xc0\xafb", b'\\"a\xef\xbf\xbd\xef\xbf\xbdb\\"', b'\\"a\\\\xc0\\\\xafb\\"'),
    (
        b"a\xed\xa0\x80b",
        b'\\"a\xef\xbf\xbd\xef\xbf\xbd\xef\xbf\xbdb\\"',
        b'\\"a\\\\xed\\\\xa0\\\\x80b\\"',
    ),
    (b"a\xc3\xa9b", b'\\"a\xc3\xa9b\\"', b'\\"a\xc3\xa9b\\"'),
    (b"a\xef\xbf\xbdb", b'\\"a\xef\xbf\xbdb\\"', b'\\"a\xef\xbf\xbdb\\"'),
    (b"a\xf0\x9f\x98\x80b", b'\\"a\xf0\x9f\x98\x80b\\"', b'\\"a\xf0\x9f\x98\x80b\\"'),
    (b"a\xcc\x81b", b'\\"a\xcc\x81b\\"', b'\\"a\xcc\x81b\\"'),
    (b"a\xc2\xa0b", b'\\"a\xc2\xa0b\\"', b'\\"a\\\\u00a0b\\"'),
    (b"a\xe2\x80\xa8b", b'\\"a\xe2\x80\xa8b\\"', b'\\"a\\\\u2028b\\"'),
    (b"a\xe2\x80\x8bb", b'\\"a\xe2\x80\x8bb\\"', b'\\"a\\\\u200bb\\"'),
    (b"a\xee\x80\x80b", b'\\"a\xee\x80\x80b\\"', b'\\"a\\\\ue000b\\"'),
    (b"a\xef\xbf\xbfb", b'\\"a\xef\xbf\xbfb\\"', b'\\"a\\\\uffffb\\"'),
    (b"a\xf4\x8f\xbf\xbfb", b'\\"a\xf4\x8f\xbf\xbfb\\"', b'\\"a\\\\U0010ffffb\\"'),
    (b"a\x80\x80b", b'\\"a\xef\xbf\xbd\xef\xbf\xbdb\\"', b'\\"a\\\\x80\\\\x80b\\"'),
    (b"a\xe2\x82b", b'\\"a\xef\xbf\xbdb\\"', b'\\"a\\\\xe2\\\\x82b\\"'),
    (
        b"a\xf4\x90\x80\x80b",
        b'\\"a\xef\xbf\xbd\xef\xbf\xbd\xef\xbf\xbd\xef\xbf\xbdb\\"',
        b'\\"a\\\\xf4\\\\x90\\\\x80\\\\x80b\\"',
    ),
    (b"a\xe2\x82\x80\x80b", b'\\"a\xe2\x82\x80\xef\xbf\xbdb\\"', b'\\"a\xe2\x82\x80\\\\x80b\\"'),
    (b"a\xf0\x9f\x9b\x9cb", b'\\"a\xf0\x9f\x9b\x9cb\\"', b'\\"a\xf0\x9f\x9b\x9cb\\"'),
    (b"a\xf0\xb1\x8d\x90b", b'\\"a\xf0\xb1\x8d\x90b\\"', b'\\"a\xf0\xb1\x8d\x90b\\"'),
    (b"a\xf0\xae\xaf\xb0b", b'\\"a\xf0\xae\xaf\xb0b\\"', b'\\"a\\\\U0002ebf0b\\"'),
    (b"a\xe3\x87\xafb", b'\\"a\xe3\x87\xafb\\"', b'\\"a\\\\u31efb\\"'),
    (b"a\xe2\xbf\xbcb", b'\\"a\xe2\xbf\xbcb\\"', b'\\"a\\\\u2ffcb\\"'),
    (b"a\xf0\x9c\xb0\x80b", b'\\"a\xf0\x9c\xb0\x80b\\"', b'\\"a\\\\U0001cc00b\\"'),
    (b"a\xe0\xa2\x97b", b'\\"a\xe0\xa2\x97b\\"', b'\\"a\\\\u0897b\\"'),
    (b"a\xf0\x9e\x97\x90b", b'\\"a\xf0\x9e\x97\x90b\\"', b'\\"a\\\\U0001e5d0b\\"'),
    (b"a\xe0\xb1\x9cb", b'\\"a\xe0\xb1\x9cb\\"', b'\\"a\\\\u0c5cb\\"'),
    (b"a\xf0\x9e\x9b\x80b", b'\\"a\xf0\x9e\x9b\x80b\\"', b'\\"a\\\\U0001e6c0b\\"'),
    (b" a", b'\\"a\\"', b'\\"a\\"'),
    (b"\ta", b'\\"a\\"', b'\\"a\\"'),
    (b"a ", b'\\"a\\"', b'\\"a\\"'),
    (b"a\t", b'\\"a\\"', b'\\"a\\"'),
    (b"a \t ", b'\\"a\\"', b'\\"a\\"'),
    (b"a\xa0", b'\\"a\xef\xbf\xbd\\"', b'\\"a\\\\xa0\\"'),
    (b"a\x80 ", b'\\"a\xef\xbf\xbd\\"', b'\\"a\\\\x80\\"'),
    (b"a \x80", b'\\"a \xef\xbf\xbd\\"', b'\\"a \\\\x80\\"'),
    *[
        (f"a{ch}".encode(), b'\\"a' + ch.encode() + b'\\"', b'\\"a\\"')
        for ch in _GO_SPACE_PAST_ASCII
    ],
    (b"a\xe2\x80\x8b", b'\\"a\xe2\x80\x8b\\"', b'\\"a\\\\u200b\\"'),
    (b"a\xe1\xa0\x8e", b'\\"a\xe1\xa0\x8e\\"', b'\\"a\\\\u180e\\"'),
    (b"a\xef\xbb\xbf", b'\\"a\xef\xbb\xbf\\"', b'\\"a\\\\ufeff\\"'),
    (b"\xc2\xa0a", b'\\"\xc2\xa0a\\"', b'\\"a\\"'),
    (b"\xe3\x80\x80a", b'\\"\xe3\x80\x80a\\"', b'\\"a\\"'),
    (b"\xe2\x80\x8ba", b'\\"\xe2\x80\x8ba\\"', b'\\"\\\\u200ba\\"'),
]


@pytest.mark.parametrize("sent, gateway, backend", _VERSIONS_NAMED)
def test_github_version_errors_name_the_value_as_real_does(
    gh_client, gh_admin_h, gh_org, sent, gateway, backend
):
    """The gateway's and the backend's 400 bytes for a value their reading, quoting and escaping
    change (``backlot.routers.github._read_api_version``, ``_go_quoted``,
    ``backlot.errors.github.rendered``)."""
    c, _ = gh_client
    headers = {"Authorization": gh_admin_h["Authorization"].encode(), "X-GitHub-Api-Version": sent}
    response = _sent_raw(c, f"/github/repos/{gh_org}/gateway/issues/1", headers)
    assert response.status_code == 400
    assert response.content == (
        b'{"message":"Bad Request","errors":"The version you specified in the '
        b'\\"X-GitHub-API-Version\\" request header, ' + gateway + b", is not a supported version. "
        b'The following versions are currently supported: \\"2026-03-10\\" (most recent) and '
        b'\\"2022-11-28\\".","documentation_url":"https://docs.github.com/rest","status":"400"}'
    )
    response = _sent_raw(c, f"/github/repos/{gh_org}/gateway/contents/README.md", headers)
    assert response.status_code == 400
    assert response.content == (
        b'{"message":"The version you specified in the \\"X-GitHub-Api-Version\\" request '
        b"header, " + backend + b", is not a supported version. The following versions are "
        b'currently supported: \\"2026-03-10\\" (most recent), and \\"2022-11-28\\"."}\n'
    )


@pytest.mark.parametrize(
    "sent, by_gateway, by_backend",
    [
        (b"2022-11-28 ", "2022-11-28", "2022-11-28"),
        (b" 2022-11-28", "2022-11-28", "2022-11-28"),
        (b"\t2026-03-10", "2026-03-10", "2026-03-10"),
        (b"2022-11-28\t", "2022-11-28", "2022-11-28"),
        (b"2026-03-10  ", "2026-03-10", "2026-03-10"),
        *[(f"2022-11-28{ch}".encode(), None, "2022-11-28") for ch in _GO_SPACE_PAST_ASCII],
        ("\xa02022-11-28".encode(), None, "2022-11-28"),
        ("2026-03-10\u2028".encode(), None, "2026-03-10"),
        ("\xa0".encode(), None, "2022-11-28"),
        ("\u3000".encode(), None, "2022-11-28"),
        *[(f"2022-11-28{ch}".encode(), None, None) for ch in "\u200b\u180e\ufeff"],
    ],
)
def test_github_api_version_is_read_with_the_whitespace_its_reader_trims(
    gh_client, gh_admin_h, gh_org, sent, by_gateway, by_backend
):
    """The version a value with whitespace around it selects, ``None`` for the version's 400, on
    each route as ``backlot.routers.github._read_api_version`` reads it: a pull's diff on the
    gateway's side and its JSON on the backend's."""
    from backlot import synth

    c, _ = gh_client
    pull = f"/github/repos/{gh_org}/gateway/pulls/{synth.github_number('gh-pr-1')}"
    for path, accept, selects in (
        (f"/github/repos/{gh_org}/gateway", b"*/*", by_gateway),
        (pull, b"application/vnd.github.diff", by_gateway),
        (f"/github/repos/{gh_org}/codebase/contents/README.md", b"*/*", by_backend),
        (pull, b"*/*", by_backend),
    ):
        headers = {
            "Authorization": gh_admin_h["Authorization"].encode(),
            "Accept": accept,
            "X-GitHub-Api-Version": sent,
        }
        response = _sent_raw(c, path, headers)
        assert response.status_code == (200 if selects else 400), (path, accept, response.content)
        assert response.headers.get("X-GitHub-Api-Version-Selected", "") == (selects or "")


def test_github_go_printable_is_unicode_15_on_this_python():
    """``_go_printable`` keeps Unicode 15.0's printable set whichever database this Python carries:
    the digest is of Python 3.12's `str.isprintable` over every code point, 3.12 carrying 15.0, so
    a Python whose database the tables beside ``_go_printable`` do not correct fails here."""
    from backlot.routers.github import _go_printable

    printed = bytes(_go_printable(chr(cp)) for cp in range(0x110000))
    assert (
        hashlib.sha256(printed).hexdigest()
        == "a24a109bc8e347f9490466c59e4160d0dc9dd1006a5be9a4c91af71cd2e7fa99"
    )


def test_github_every_answer_carries_a_request_id(gh_client, gh_admin_h, gh_org, monkeypatch):
    """Real puts an `x-github-request-id` on every answer its API gives, served or refused, code
    search's included, and its last field is the request's own second (the measurement is in
    ``backlot.routers.github.request_id``, the answers below among it). A client that logs it for a
    support ticket has nothing to log without it."""
    from backlot.routers import github as gh

    c, _ = gh_client
    shape = re.compile(r"[0-9A-F]{4}:[0-9A-F]{4,6}:[0-9A-F]{6,7}:[0-9A-F]{6,7}:[0-9A-F]{8}")
    repo = f"/github/repos/{gh_org}/gateway"
    before = int(time.time())
    answers = [
        (c.get(repo, headers=gh_admin_h), 200),
        (c.get("/github/rate_limit", headers=gh_admin_h), 200),
        (c.get("/github/user/repos", headers=gh_admin_h), 200),
        (c.head(repo, headers=gh_admin_h), 200),
        (c.get(repo, headers={**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"}), 400),
        (c.get("/github/user/repos"), 401),
        (c.get(f"/github/repos/{gh_org}/ghost", headers={"Authorization": "Bearer nope"}), 401),
        (c.get("/github/nonexistent-route-zz", headers=gh_admin_h), 404),
        (c.get(f"{repo}/", headers=gh_admin_h), 404),
        (c.get(f"{repo}/commits/", headers=gh_admin_h), 422),
        (c.get("/github/search/code", headers=gh_admin_h, params={"q": "helper"}), 200),
        (c.get("/github/search/code", params={"q": "helper"}), 401),
    ]
    # a spent window's refusal, which the rate-limit middleware answers before any route runs
    monkeypatch.setitem(gh.RATE_LIMITS, "core", gh._ResourceLimit(1, 5000, gh.RATE_LIMIT_WINDOW))
    monkeypatch.setitem(
        gh.RATE_LIMITS, "search", gh._ResourceLimit(1, 30, gh.SEARCH_RATE_LIMIT_WINDOW)
    )
    c.app.state.github_rate_limits = gh.RateLimitWindows()
    for path, params in ((repo, None), ("/github/search/issues", {"q": "x"})):
        c.get(path, params=params)
        answers.append((c.get(path, params=params), 403))
    after = int(time.time())
    for r, status in answers:
        assert r.status_code == status, r.request.url
        rid = r.headers["x-github-request-id"]
        assert shape.fullmatch(rid), rid
        assert before <= int(rid.rsplit(":", 1)[1], 16) <= after, rid
        # one `Date`, the id's second or later, as on real (``backlot.main._Dated``)
        (date,) = r.headers.get_list("date")
        assert int(rid.rsplit(":", 1)[1], 16) <= _date_second(date) <= after, (rid, date)
    # seeded from the request: the same request gets the same first four fields
    first = c.get(repo, headers=gh_admin_h).headers["x-github-request-id"]
    again = c.get(repo, headers=gh_admin_h).headers["x-github-request-id"]
    assert first.rsplit(":", 1)[0] == again.rsplit(":", 1)[0]
    assert c.get("/health").headers.get("x-github-request-id") is None
    assert len(c.get("/health").headers.get_list("date")) == 1
    # Starlette's 500 for an exception no handler takes carries one `Date` too. No `with`: a second
    # lifespan on the app would overwrite the state gh_client started.
    from tests._helpers import TestClient

    def crash(*_):
        raise RuntimeError

    monkeypatch.setattr(gh, "request_id", crash)
    crashed = TestClient(c.app, raise_server_exceptions=False).get(repo, headers=gh_admin_h)
    assert (crashed.status_code, len(crashed.headers.get_list("date"))) == (500, 1)


def _date_second(date: str) -> int:
    from email.utils import parsedate_to_datetime

    return int(parsedate_to_datetime(date).timestamp())


def test_github_answers_over_uvicorn_carry_one_date_no_earlier_than_their_request_id(live_server):
    """The `/slack` and `/health` answers carry one `Date` as well."""
    import httpx

    base_url, settings = live_server
    h = {"Authorization": f"Bearer {settings.admin_token}"}
    rows = [
        ("/github/rate_limit", h),
        ("/github/nonexistent-route-zz", h),
        ("/github/user/repos", {}),
        ("/slack/api/api.test", {}),
        ("/health", {}),
    ]
    got = {}
    with httpx.Client(base_url=base_url, timeout=10) as client:
        time.sleep(1 - time.time() % 1 + 0.02)  # just after a second starts
        for path, headers in rows:
            r = client.get(path, headers=headers)
            dates = r.headers.get_list("date")
            rid = r.headers.get("x-github-request-id")
            behind = (
                rid is not None
                and len(dates) == 1
                and (_date_second(dates[0]) < int(rid.rsplit(":", 1)[1], 16))
            )
            got[path] = (len(dates), behind)
    assert got == {path: (1, False) for path, _ in rows}


# --- a pull is a pull, not an issue with extra keys -------------


# `diffable`'s pulls as the admin lists them with `state=all`, by `head.label`, newest first.
_DIFFABLE_PULLS = [
    "acme:chore/rename",
    "outsider:fix/from-a-fork",
    "acme:hana/key-rotation",
    "acme:feature",
    "acme:fix/argv",
    "acme:feature",
    "acme:chore/own-head-repo",
]

# `base` and `head` on `diffable`'s pull listing, spelt as the requests on psf/requests that
# `list_pulls` names were, with the `head.label`s of the pulls each answers.
_PULL_BASE_HEAD_ROWS = [
    ({"base": "main"}, _DIFFABLE_PULLS),
    ({"base": "zz-no-branch"}, []),
    ({"base": "MAIN"}, []),
    ({"base": ""}, []),
    ({"head": "acme:fix/argv"}, ["acme:fix/argv"]),
    ({"head": "ACME:fix/argv"}, ["acme:fix/argv"]),
    ({"head": "acme:FIX/ARGV"}, []),
    ({"head": "ACME:FIX/ARGV"}, []),
    ({"head": "acme:zz-no-branch"}, []),
    # the two pulls whose records state no head branch
    ({"head": "acme:feature"}, ["acme:feature", "acme:feature"]),
    ({"head": "outsider:fix/from-a-fork"}, ["outsider:fix/from-a-fork"]),
    ({"head": "OUTSIDER:fix/from-a-fork"}, ["outsider:fix/from-a-fork"]),
    ({"head": "fix/argv"}, _DIFFABLE_PULLS),
    ({"head": "acme"}, _DIFFABLE_PULLS),
    ({"head": ""}, _DIFFABLE_PULLS),
    ({"head": "acme:"}, _DIFFABLE_PULLS),
    ({"head": "acme::"}, _DIFFABLE_PULLS),
    ({"head": ":"}, _DIFFABLE_PULLS),
    ({"head": ":fix/argv"}, []),
    ({"head": "::fix/argv"}, []),
    ({"head": "acme:fix/argv:x"}, []),
    ({"head": "acme/diffable:fix/argv"}, []),
    ({"base": "main", "head": "acme:fix/argv"}, ["acme:fix/argv"]),
    ({"base": "zz-no-branch", "head": "acme:fix/argv"}, []),
]


def test_github_pull_listing_filters_by_base_and_by_owner_and_branch(gh_client, gh_admin_h, gh_org):
    c, _ = gh_client
    path = f"/github/repos/{gh_org}/diffable/pulls"
    got = {}
    for params, _ in _PULL_BASE_HEAD_ROWS:
        r = c.get(path, headers=gh_admin_h, params={"state": "all", **params})
        got[str(params)] = (r.status_code, [p["head"]["label"] for p in r.json()])
    assert got == {str(params): (200, labels) for params, labels in _PULL_BASE_HEAD_ROWS}
    # the next-page link carries `base` and `head` as sent, a `head` that filters nothing too
    for params, echoed in (
        ({"base": "main"}, "base=main"),
        ({"head": "acme"}, "head=acme"),
        ({"head": ""}, "head=&"),
    ):
        r = c.get(path, headers=gh_admin_h, params={"state": "all", **params, "per_page": 1})
        assert echoed in r.headers["link"], params


def test_github_pull_and_issue_views_are_distinct_objects(gh_client, gh_admin_h, gh_org):
    """Real GitHub models a PR's issue view and its pull view as two distinct nodes with two
    distinct field sets, so neither the id nor the body may be the other's.

    The pull carries hypermedia an issue does not (`_links`, `review_comments_url`, …) and carries
    none of the issue-only fields. `pull_request` is the clearest of those: that marker exists to
    tell a caller an ISSUE is really a pull, and a pull has no reason to point at itself. Both key
    sets were diffed against api.github.com."""
    c, _ = gh_client
    from backlot import synth

    num = synth.github_number("gh-pr-1")
    pull = c.get(f"/github/repos/{gh_org}/gateway/pulls/{num}", headers=gh_admin_h).json()
    decoded = base64.b64decode(pull["node_id"] + "==").decode()
    assert "PullRequest" in decoded and "Issue" not in decoded

    issue = c.get(f"/github/repos/{gh_org}/gateway/issues/{num}", headers=gh_admin_h).json()
    assert "pull_request" in issue  # sanity: this is the PR seen as an issue
    assert "Issue" in base64.b64decode(issue["node_id"] + "==").decode()

    assert ISSUE_ONLY_FIELDS.isdisjoint(pull), sorted(ISSUE_ONLY_FIELDS & set(pull))
    assert ISSUE_ONLY_FIELDS <= set(issue), sorted(ISSUE_ONLY_FIELDS - set(issue))
    assert PULL_ONLY_FIELDS <= set(pull), sorted(PULL_ONLY_FIELDS - set(pull))
    assert PULL_ONLY_FIELDS.isdisjoint(issue), sorted(PULL_ONLY_FIELDS & set(issue))
    # ...and the listing serves the same object the single-pull route does, less the members only
    # the single pull carries
    listed = c.get(
        f"/github/repos/{gh_org}/gateway/pulls", headers=gh_admin_h, params={"state": "all"}
    ).json()
    assert set(pull) - set(listed[0]) == LISTING_OMITS
    assert set(listed[0]) <= set(pull)

    # `_links` is the hypermedia the field set exists for: every href is one of the pull's own
    # sub-resources, and `review_comment` stays the template real serves.
    links = pull["_links"]
    assert links["self"]["href"] == pull["url"] and links["issue"]["href"] == pull["issue_url"]
    assert links["html"]["href"] == pull["html_url"]
    assert links["review_comments"]["href"] == pull["review_comments_url"]
    assert links["review_comment"]["href"] == pull["review_comment_url"]
    assert links["review_comment"]["href"].endswith("/pulls/comments{/number}")
    assert links["commits"]["href"] == pull["commits_url"]
    assert links["statuses"]["href"] == pull["statuses_url"]
    assert pull["statuses_url"].endswith("/statuses/" + pull["head"]["sha"])
    assert pull["auto_merge"] is None and pull["maintainer_can_modify"] is False


# --- pull changeset: /pulls/{n}/files and the diff media types --------


@pytest.fixture(scope="module")
def diff_pr(gh_client, gh_admin_h, gh_org):
    """(client, headers, org, pull_number) for the 'diffable' repo's synthesized-changeset PR."""
    c, _ = gh_client
    from backlot import synth

    return c, gh_admin_h, gh_org, synth.github_number("gh-diff-pr")


@pytest.fixture(scope="module")
def declared_pr(gh_client, gh_admin_h, gh_org):
    """Same, for the pull that declares its own changeset via `changed_paths`."""
    c, _ = gh_client
    from backlot import synth

    return c, gh_admin_h, gh_org, synth.github_number("gh-diff-pr-declared")


def test_github_pull_files_lists_the_changed_files(diff_pr):
    """The real API's shape, agreeing with the pull object's own counts — a contradiction between
    it — and stable across calls, since the whole changeset is derived from the pull's served key."""
    c, h, org, num = diff_pr
    r = c.get(f"/github/repos/{org}/diffable/pulls/{num}/files", headers=h)
    assert r.status_code == 200
    files = r.json()
    assert files, "a PR in a repo with file docs must report a changeset"
    tree_paths = {
        e["path"]
        for e in c.get(
            f"/github/repos/{org}/diffable/git/trees/main", headers=h, params={"recursive": "1"}
        ).json()["tree"]
    }
    for f in files:
        assert {"filename", "status", "additions", "deletions", "changes", "sha"} <= set(f)
        assert f["filename"] in tree_paths  # never invents a path the repo doesn't have
        # not "removed": the snapshot is the pull's head, and a file named as removed would still
        # be in the tree — see the changeset note in the router
        assert f["status"] in ("added", "modified")
        assert f["changes"] == f["additions"] + f["deletions"]
        assert f["blob_url"] and f["raw_url"] and f["contents_url"]

    pull = c.get(f"/github/repos/{org}/diffable/pulls/{num}", headers=h).json()
    assert pull["changed_files"] == len(files)
    assert pull["additions"] == sum(f["additions"] for f in files)
    assert pull["deletions"] == sum(f["deletions"] for f in files)
    assert c.get(f"/github/repos/{org}/diffable/pulls/{num}/files", headers=h).json() == files


@pytest.mark.parametrize("which", ["synthesized", "declared", "commit"])
def test_github_pull_diff_reverse_applies_with_real_git(
    gh_client, gh_admin_h, gh_org, tmp_path, which
):
    """The claim a synthesized diff has to earn: real `git apply` accepts it.

    The snapshot Backlot serves IS the pull's head (and the repository's snapshot commit), so
    `git apply --reverse` must be able to walk it back to the base. Nothing weaker proves it — a
    hunk header off by one line, or context that doesn't match the file, still looks like a diff
    and still passes a shape assertion. Run for both pull changeset kinds and the snapshot commit.
    """
    import shutil
    import subprocess

    from backlot import synth

    if shutil.which("git") is None:  # pragma: no cover - git is present everywhere this runs
        pytest.skip("git not available")
    c, _ = gh_client
    if which == "commit":
        path = f"/github/repos/{gh_org}/diffable/commits/main"
    else:
        num = synth.github_number("gh-diff-pr" if which == "synthesized" else "gh-diff-pr-declared")
        path = f"/github/repos/{gh_org}/diffable/pulls/{num}"
    diff = c.get(
        path,
        headers={**gh_admin_h, "Accept": "application/vnd.github.diff"},
    ).text
    assert diff, "the changeset must not be empty for this repo"

    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=wt, check=True)
    tree = c.get(
        f"/github/repos/{gh_org}/diffable/git/trees/main",
        headers=gh_admin_h,
        params={"recursive": "1"},
    ).json()["tree"]
    for e in tree:
        if e["type"] != "blob":
            continue
        raw = c.get(
            f"/github/repos/{gh_org}/diffable/contents/{e['path']}",
            headers={**gh_admin_h, "Accept": "application/vnd.github.raw"},
        ).text
        dest = wt / e["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(raw, encoding="utf-8", newline="\n")
    (wt / "pr.diff").write_text(diff, encoding="utf-8", newline="\n")
    r = subprocess.run(
        ["git", "apply", "--reverse", "--check", "-v", "pr.diff"],
        cwd=wt,
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
    )
    assert r.returncode == 0, f"git rejected the diff:\n{r.stderr}\n---\n{diff}"


def test_github_pull_files_empty_when_the_repo_has_no_file_docs(tmp_path):
    """No file docs means no snapshot to diff against, so the changeset is empty rather than
    invented — and the pull object's counts follow it down to zero."""
    from backlot.routers.github import _pr_files, _pr_obj

    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "pr-nofiles",
                "repo": "bare",
                "title": "PR against a repo with no code",
                "content": "body",
                "author_email": "a@x.com",
                "subtype": "pull_request",
            }
        ],
    )
    conn = store.connect_ro(s.db_path)
    row = _gh_row(conn, "PR against a repo with no code")
    assert _pr_files(conn, "org", "bare", row, "http://m/github") == []
    pr = _pr_obj(conn, "org", "bare", row, "http://m/github")
    assert (pr["changed_files"], pr["additions"], pr["deletions"]) == (0, 0, 0)


def test_github_pull_accept_diff_returns_a_unified_diff(diff_pr, gh_admin_h, gh_org):
    """`…diff` is a representation of the pull resource, so the default `Accept` still gets JSON and
    an ISSUE — which has no diff — gets its JSON too, as real GitHub does."""
    c, h, org, num = diff_pr
    r = c.get(
        f"/github/repos/{org}/diffable/pulls/{num}",
        headers={**h, "Accept": "application/vnd.github.diff"},
    )
    assert r.status_code == 200
    assert not r.text.startswith("{"), "a diff request must not get the pull's JSON"
    assert "diff" in r.headers["content-type"]
    files = c.get(f"/github/repos/{org}/diffable/pulls/{num}/files", headers=h).json()
    for f in files:
        assert f"diff --git a/{f['filename']} b/{f['filename']}" in r.text
        if f.get("patch"):
            assert f["patch"] in r.text

    body = c.get(f"/github/repos/{org}/diffable/pulls/{num}", headers=h).json()
    assert body["number"] == num and body["title"] == "Tighten the run() argv handling"

    from backlot import synth

    issue_num = synth.github_number("gh-issue-1")
    issue = c.get(
        f"/github/repos/{gh_org}/gateway/issues/{issue_num}",
        headers={**gh_admin_h, "Accept": "application/vnd.github.diff"},
    ).json()
    assert issue["number"] == issue_num


# What api.github.com served a pull for each `Accept` at 2022-11-28 (see `_accept_types` and
# `_wildcard_leads`).
_PULL_SERVED_AS = {
    "*/*\t;q=0.9, application/vnd.github.diff;q=0.5": "json",
    "*/*\xa0;q=0.1, application/vnd.github.diff;q=0.5": "json",
    "application/vnd.github.diff x;q=0, application/json": "diff",
    "application/vnd.github.DIFF": "json",
    "APPLICATION/VND.GITHUB.DIFF": "json",
    "application/VND.github.diff": "diff",
    "Application/vnd.github.diff": "diff",
    "application/vnd.GitHub.diff": "diff",
    "application/vnd.github.V3.diff": "diff",
    "application/vnd.github.diff+JSON": "diff",
    "application/vnd.github.diff;q=0": "json",
    "application/vnd.github.diff; q=0, application/json": "json",
    "application/vnd.github.diff;Q=0": "diff",
    "application/vnd.github.diff; q = 0": "diff",
    "application/vnd.github.diff;charset=utf-8;q=0": "diff",
    "application/vnd.github.diff;q=0;charset=utf-8": "json",
    "application/vnd.github.diff;q=abc": "diff",
    "application/vnd.github.diff;q=-0": "diff",
    "application/vnd.github.diff;q=+0": "diff",
    "application/vnd.github.diff;q=-0.0": "diff",
    "application/vnd.github.diff;q= 0": "diff",
    "application/vnd.github.diff;q=0;q=1": "diff",
    'application/vnd.github.diff;q="0"': "json",
    'application/vnd.github.diff;q=0"': "json",
    "application/vnd.github.diff;q=1;q=0": "json",
    "application/vnd.github.diff;q=0.000": "json",
    "application/vnd.github.diff;q=0e0": "json",
    "application/vnd.github.diff;q=0_0": "json",
    "application/vnd.github.diff;q=00": "json",
    "application/vnd.github.diff;q=.0": "json",
    "application/vnd.github.diff;q=0 ": "json",
    'application/vnd.github.diff;q="1"': "diff",
    'application/vnd.github.diff;q="0.5"': "diff",
    "application/vnd.github.diff;q='0'": "diff",
    'application/vnd.github.diff;q="0': "diff",
    "application/vnd.github.diff;q=0abc": "diff",
    "application/vnd.github.diff;foo=bar;q=0": "json",
    "application/vnd.github.diff;Foo=bar;q=0": "json",
    "application/vnd.github.diff;level=1;q=0": "json",
    "application/vnd.github.diff;CHARSET=x;q=0": "json",
    "application/vnd.github.diff;charset=x;q=0": "json",
    "application/vnd.github.diff;charset=;q=0": "json",
    "application/vnd.github.diff;charset=utf8;q=0": "json",
    'application/vnd.github.diff;charset="utf-8";q=0': "json",
    "application/vnd.github.diff;charset=ascii;q=0": "json",
    "application/vnd.github.diff;charset=UTF-8;q=0": "diff",
    "application/vnd.github.diff;CHARSET=utf-8;q=0": "diff",
    "application/vnd.github.diff;charset=iso-8859-1;q=0": "diff",
    "application/vnd.github.diff;charset=utf-16;q=0": "diff",
    "application/vnd.github.diff;q=1;foo=bar;q=0": "json",
    "application/vnd.github.diff;foo=bar;q=1;q=0": "json",
    "application/vnd.github.diff;q=0;foo=bar;q=1": "diff",
    "application/vnd.github.diff;q=1;charset=utf-8;q=0": "diff",
    "application/vnd.github.diff;q=0;charset=utf-8;q=1": "json",
    "application/vnd.github.diff;charset=utf-8;foo=bar;q=0": "diff",
    "application/vnd.github.diff;foo=bar;charset=utf-8;q=0": "diff",
    "application/vnd.github.diff;foo=a-b;q=0": "diff",
    "application/vnd.github.diff;foo=utf-8;q=0": "diff",
    "application/vnd.github.diff;foo=a.b;q=0": "json",
    "application/vnd.github.diff;foo;q=0": "diff",
    "application/vnd.github.diff;foo-bar=x;q=0": "diff",
    "application/vnd.github.diff;q=0.5-;q=0": "diff",
    "application/vnd.github.diff;q=0e-1": "diff",
    'application/vnd.github.diff;foo="a-b";q=0': "json",
    "application/vnd.github.diff;foo=;q=0": "json",
    "application/vnd.github.diff;charset=utf-8": "diff",
    "text/plain, application/vnd.github.diff": "diff",
    "application/vnd.github.diff;q=0.5": "diff",
    "application/vnd.github.patch;q=0": "patch",
    "application/vnd.github.patch;q=0.5, application/json;q=1": "patch",
    "application/vnd.github.diff;q=\xa00": "diff",
    "application/vnd.github.diff;q=0\xa0": "json",
    "application/vnd.github.diff, application/vnd.github.patch": "diff",
    "application/vnd.github.patch, application/vnd.github.diff": "diff",
    "application/vnd.github.diff;q=0.1, application/vnd.github.patch;q=0.9": "diff",
    "application/vnd.github.patch;q=0.1, application/vnd.github.diff;q=0.9": "diff",
    "application/vnd.github.diff;q=0, application/vnd.github.patch": "diff",
    "application/vnd.github.patch;q=0, application/vnd.github.diff": "diff",
    "application/vnd.github.diff;q=0, application/vnd.github.patch;q=0": "diff",
    "*/*;q=0.9, application/vnd.github.diff;q=0.5": "json",
    "application/vnd.github.diff;q=0.5, */*;q=0.9": "json",
    "*/*;q=0.9, application/vnd.github.patch;q=0.5": "json",
    "*/*;q=0.9, application/vnd.github.diff;q=0, application/vnd.github.patch;q=0.5": "json",
    "*/*;q=0.5, application/vnd.github.diff;q=0.5": "diff",
    "*/*;q=1, application/vnd.github.diff": "diff",
    "application/json;q=0.9, application/vnd.github.diff;q=0.5": "diff",
    "application/*;q=0.9, application/vnd.github.diff;q=0.5": "diff",
    "text/html, */*;q=0.9, application/vnd.github.diff;q=0.5": "diff",
    "text/plain;q=0.95, */*;q=0.9, application/vnd.github.patch;q=0.5": "patch",
    "*;q=0.9, application/vnd.github.diff;q=0.5": "diff",
    "*/*;q=abc, application/vnd.github.diff;q=0.5": "diff",
    "*/*;q=0.9, application/vnd.github.diff;q=0.5, application/vnd.github.patch": "diff",
}


def test_github_pull_is_served_as_the_representation_accept_names(diff_pr):
    c, h, org, num = diff_pr
    starts = {"json": "{", "diff": "diff --git ", "patch": "From "}
    served = {}
    for accept in _PULL_SERVED_AS:
        headers = {**{k: v.encode() for k, v in h.items()}, "Accept": accept.encode("latin-1")}
        r = _sent_raw(c, f"/github/repos/{org}/diffable/pulls/{num}", headers)
        kind = next((k for k, start in starts.items() if r.text.startswith(start)), r.text[:20])
        served[accept] = kind if r.status_code == 200 else r.status_code
    assert served == _PULL_SERVED_AS


_PULL_CONTENT_TYPE = [
    (
        "application/json;q=nan, text/plain;q=0, application/vnd.github.diff;q=0.5",
        "application/vnd.github.diff,application/json,text/plain",
    ),
    (
        "text/plain;q=0, application/json;q=nan, application/vnd.github.diff;q=0.5",
        "application/vnd.github.diff,text/plain,application/json",
    ),
    ("*/ *, application/vnd.github.diff", "application/vnd.github.diff,*/"),
    (
        "application/vnd.github.diff\t, application/json",
        "application/vnd.github.diff\t,application/json",
    ),
    (
        "application/json\t, application/vnd.github.diff",
        "application/json\t,application/vnd.github.diff",
    ),
    (
        "application/vnd.github.diff\t;q=0.5, application/json",
        "application/json,application/vnd.github.diff\t",
    ),
    (
        "application/vnd.github.diff \t, application/json",
        "application/vnd.github.diff\t,application/json",
    ),
    (
        "application/vnd.github.diff\t , application/json",
        "application/vnd.github.diff\t,application/json",
    ),
    (
        "\tapplication/vnd.github.diff, application/json",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff , application/json",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff\xa0, application/json",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff\xa0\t, application/json",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff\t\xa0\t, application/json",
        "application/vnd.github.diff\t,application/json",
    ),
    (
        "application/vnd.github.diff\t \t, application/json",
        "application/vnd.github.diff\t\t,application/json",
    ),
    (
        "application/vnd.github.diff\tx, application/json",
        "application/vnd.github.diff\t,application/json",
    ),
    (
        "application/vnd.github.diff\xa0;q=0.5, application/json",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/json, application/vnd.github.diff\t",
        "application/json,application/vnd.github.diff",
    ),
    (
        "application/json, application/vnd.github.diff\t\xa0",
        "application/json,application/vnd.github.diff\t",
    ),
    (
        "\xa0application/vnd.github.diff, application/json",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.9, application/json;q=0.5e1",
        "application/json,application/vnd.github.diff",
    ),
    ("application/vnd.github.v3.diff", "application/vnd.github.v3.diff"),
    ("Application/vnd.github.diff", "Application/vnd.github.diff"),
    ("application/vnd.github.diff;foo=bar", "application/vnd.github.diff"),
    (
        "application/json, application/vnd.github.diff",
        "application/json,application/vnd.github.diff",
    ),
    ("*/*, application/vnd.github.diff", "application/vnd.github.diff,*/*"),
    (
        "application/json;q=0.1, application/vnd.github.diff;q=0.9, text/plain;q=0.5",
        "application/vnd.github.diff,text/plain,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.9, application/json;q=0",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff, application/vnd.github.diff",
        "application/vnd.github.diff,application/vnd.github.diff",
    ),
    (
        "text/*, application/*, application/vnd.github.diff",
        "application/vnd.github.diff,text/*,application/*",
    ),
    (
        "application/vnd.github.diff;Q=0.1, application/json;q=0.5",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q = 0.1, application/json;q=0.5",
        "application/vnd.github.diff,application/json",
    ),
    ("application/vnd.github.v3.patch+json", "application/vnd.github.v3.patch+json"),
    ("*/*, text/*, application/vnd.github.diff", "application/vnd.github.diff,text/*,*/*"),
    (
        "application/*, */*, text/*, application/vnd.github.diff",
        "application/vnd.github.diff,application/*,text/*,*/*",
    ),
    ("application/vnd.github.diff,", "application/vnd.github.diff"),
    (",application/vnd.github.diff", "application/vnd.github.diff"),
    (";q=0.5, application/vnd.github.diff", "application/vnd.github.diff"),
    (
        "application/vnd.github.diff,,application/json",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q=0.1;q=0.9",
        "application/json,application/vnd.github.diff",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q=0.9;q=0.1",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;foo=bar;q=0.1",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;charset=utf-8;q=0.1",
        "application/json,application/vnd.github.diff",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q=+0.9",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q= 0.9",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q=inf",
        "application/vnd.github.diff,application/json",
    ),
    (
        'application/json;q="0.1", application/vnd.github.diff;q=0.5',
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/json;q=abc, text/plain;q=0, application/vnd.github.diff",
        "application/vnd.github.diff,application/json,text/plain",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;foo=a-b;q=0.1",
        "application/json,application/vnd.github.diff",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q=0.1-;q=0.9",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;charset=x;q=0.1",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q=1e-1",
        "application/json,application/vnd.github.diff",
    ),
    (
        'application/vnd.github.diff;q=0.5, application/json;q="0.9"',
        "application/json,application/vnd.github.diff",
    ),
    (
        "application/json;q=-0.9, text/plain;q=0, application/vnd.github.diff",
        "application/vnd.github.diff,application/json,text/plain",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json; q=0.1",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;a.b=c;q=0.1",
        "application/vnd.github.diff,application/json",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;foo=\xe9;q=0.1",
        "application/json,application/vnd.github.diff",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q=0.9\xa0;q=0.1",
        "application/json,application/vnd.github.diff",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q=0.9x",
        "application/json,application/vnd.github.diff",
    ),
    (
        "application/vnd.github.diff;q=0.5, application/json;q=.9x",
        "application/json,application/vnd.github.diff",
    ),
    (
        "application/json,\xa0application/vnd.github.diff",
        "application/json,application/vnd.github.diff",
    ),
]


#: The `(Content-Type, representation)` a commit is served with under each `Accept`, in the
#: measurements `get_commit` records (`psf/requests` `commits/{ref}`): `diff`, `patch` and `sha`
#: echo the members in the order `_representation_content_type` gives, and
#: `application/json; charset=utf-8` is the commit's JSON.
_COMMIT_SERVED_AS = {
    "application/vnd.github.sha": ("application/vnd.github.sha; charset=utf-8", "sha"),
    "application/vnd.github.sha+json": ("application/vnd.github.sha+json; charset=utf-8", "sha"),
    "application/vnd.github.v3.sha": ("application/vnd.github.v3.sha; charset=utf-8", "sha"),
    "application/vnd.github.v3.sha+json": (
        "application/vnd.github.v3.sha+json; charset=utf-8",
        "sha",
    ),
    "application/vnd.GitHub.sha": ("application/vnd.GitHub.sha; charset=utf-8", "sha"),
    "application/vnd.github.V3.sha": ("application/vnd.github.V3.sha; charset=utf-8", "sha"),
    "application/vnd.github.sha;q=0": ("application/vnd.github.sha; charset=utf-8", "sha"),
    "application/vnd.github.sha x;q=0, application/json": (
        "application/vnd.github.sha,application/json; charset=utf-8",
        "sha",
    ),
    "application/vnd.github.sha; q=0, application/json": (
        "application/json,application/vnd.github.sha; charset=utf-8",
        "sha",
    ),
    "application/vnd.github.sha;q=1;q=0": ("application/vnd.github.sha; charset=utf-8", "sha"),
    'application/vnd.github.sha;q="0"': ("application/vnd.github.sha; charset=utf-8", "sha"),
    "application/vnd.github.sha;q=00": ("application/vnd.github.sha; charset=utf-8", "sha"),
    "application/vnd.github.sha;charset=utf-8;q=0": (
        "application/vnd.github.sha; charset=utf-8",
        "sha",
    ),
    "application/vnd.github.sha;q=0;charset=utf-8": (
        "application/vnd.github.sha; charset=utf-8",
        "sha",
    ),
    "text/html, application/vnd.github.sha": (
        "text/html,application/vnd.github.sha; charset=utf-8",
        "sha",
    ),
    "application/vnd.github.sha, text/html": (
        "application/vnd.github.sha,text/html; charset=utf-8",
        "sha",
    ),
    "application/vnd.github.sha, application/vnd.github.raw": (
        "application/vnd.github.sha,application/vnd.github.raw; charset=utf-8",
        "sha",
    ),
    "application/vnd.github.sha, application/json;q=0.9": (
        "application/vnd.github.sha,application/json; charset=utf-8",
        "sha",
    ),
    "*/*, application/vnd.github.sha": ("application/vnd.github.sha,*/*; charset=utf-8", "sha"),
    "application/vnd.github.diff": ("application/vnd.github.diff; charset=utf-8", "diff"),
    "application/vnd.github.v3.diff": ("application/vnd.github.v3.diff; charset=utf-8", "diff"),
    "application/vnd.github.diff+json": ("application/vnd.github.diff+json; charset=utf-8", "diff"),
    "application/vnd.github.v3.diff+json": (
        "application/vnd.github.v3.diff+json; charset=utf-8",
        "diff",
    ),
    "Application/vnd.github.diff": ("Application/vnd.github.diff; charset=utf-8", "diff"),
    "application/vnd.github.patch": ("application/vnd.github.patch; charset=utf-8", "patch"),
    "application/vnd.github.v3.patch": ("application/vnd.github.v3.patch; charset=utf-8", "patch"),
    "application/vnd.github.patch+json": (
        "application/vnd.github.patch+json; charset=utf-8",
        "patch",
    ),
    "application/vnd.github.v3.patch+json": (
        "application/vnd.github.v3.patch+json; charset=utf-8",
        "patch",
    ),
    "application/vnd.github.patch;q=0": ("application/vnd.github.patch; charset=utf-8", "patch"),
    "application/vnd.github.diff, application/vnd.github.patch": (
        "application/vnd.github.diff,application/vnd.github.patch; charset=utf-8",
        "diff",
    ),
    "application/vnd.github.patch, application/vnd.github.diff": (
        "application/vnd.github.patch,application/vnd.github.diff; charset=utf-8",
        "diff",
    ),
    "application/vnd.github.sha, application/vnd.github.diff": (
        "application/vnd.github.sha,application/vnd.github.diff; charset=utf-8",
        "diff",
    ),
    "application/vnd.github.diff, application/vnd.github.sha": (
        "application/vnd.github.diff,application/vnd.github.sha; charset=utf-8",
        "diff",
    ),
    "application/vnd.github.sha, application/vnd.github.patch": (
        "application/vnd.github.sha,application/vnd.github.patch; charset=utf-8",
        "patch",
    ),
    "application/vnd.github.diff;q=0, application/vnd.github.sha": (
        "application/vnd.github.sha,application/vnd.github.diff; charset=utf-8",
        "diff",
    ),
    "application/vnd.github.sha;q=0, application/vnd.github.diff;q=0": (
        "application/vnd.github.sha,application/vnd.github.diff; charset=utf-8",
        "diff",
    ),
    "application/vnd.github.diff;q=0": ("application/vnd.github.diff; charset=utf-8", "diff"),
    "application/vnd.github.diff;q=0, application/json": (
        "application/json,application/vnd.github.diff; charset=utf-8",
        "diff",
    ),
    "application/vnd.github.patch, application/vnd.github.sha": (
        "application/vnd.github.patch,application/vnd.github.sha; charset=utf-8",
        "patch",
    ),
    "application/vnd.github.diff;q=0, */*": ("application/json; charset=utf-8", "json"),
    "application/vnd.github.PATCH": ("application/json; charset=utf-8", "json"),
    "application/vnd.github.raw": ("application/json; charset=utf-8", "json"),
    "Application/vnd.github.SHA": ("application/json; charset=utf-8", "json"),
    "Application/vnd.github.DIFF": ("application/json; charset=utf-8", "json"),
    "*/*": ("application/json; charset=utf-8", "json"),
    "*/*;q=0.9, application/vnd.github.sha;q=0.5": ("application/json; charset=utf-8", "json"),
    "*/*;q=0.9, application/vnd.github.diff;q=0.5": ("application/json; charset=utf-8", "json"),
    "*/*;q=0.9, application/vnd.github.patch;q=0.5": ("application/json; charset=utf-8", "json"),
    "application/vnd.github.sha;q=0, */*": ("application/json; charset=utf-8", "json"),
}


def test_github_commit_is_served_as_the_representation_accept_names(gh_client, gh_admin_h, gh_org):
    """`commits/main` under each `Accept` of `_COMMIT_SERVED_AS`, with the `etag` and
    `x-github-media-type` each representation carries; a patch ends with `---`, its diffstat and
    the diff."""
    c, _ = gh_client
    repo = f"/github/repos/{gh_org}/codebase"
    commit = c.get(f"{repo}/commits/main", headers=gh_admin_h).json()
    sha = commit["sha"]
    diff = c.get(
        f"{repo}/commits/main", headers={**gh_admin_h, "Accept": "application/vnd.github.diff"}
    ).text
    answers, etags, media_types = {}, {}, {}
    for accept in _COMMIT_SERVED_AS:
        headers = {
            **{k: v.encode() for k, v in gh_admin_h.items()},
            "Accept": accept.encode("latin-1"),
        }
        r = _sent_raw(c, f"{repo}/commits/main", headers)
        lines = r.text.splitlines()
        if r.content == sha.encode():
            body = "sha"
        elif r.text.startswith("diff --git a/") and "\nindex " in r.text:
            body = "diff"
        elif (
            len(lines) >= 4
            and lines[0] == f"From {sha} Mon Sep 17 00:00:00 2001"
            and lines[1].startswith("From: ")
            and lines[2].startswith("Date: ")
            and lines[3].startswith("Subject: [PATCH] ")
            and r.text.endswith(diff)
            and re.search(r"\n---\n(?: .*\n)+\n\Z", r.text.removesuffix(diff))
        ):
            body = "patch"
        else:
            body = "json" if r.text.startswith("{") and r.json() == commit else r.text[:30]
        answers[accept] = (r.status_code, r.headers["content-type"], body)
        if body in ("sha", "diff", "patch"):
            etags[accept] = r.headers.get("etag")
        media_types[accept] = r.headers.get("x-github-media-type")
    assert answers == {a: (200, ct, kind) for a, (ct, kind) in _COMMIT_SERVED_AS.items()}
    assert {a: etags[a] for a, (_, k) in _COMMIT_SERVED_AS.items() if k == "sha"} == {
        a: f'"{sha}"' for a, (_, k) in _COMMIT_SERVED_AS.items() if k == "sha"
    }
    diff_patch_etags = {
        a: etags[a] for a, (_, k) in _COMMIT_SERVED_AS.items() if k in ("diff", "patch")
    }
    assert all(e and re.fullmatch(r'"[0-9a-f]{64}"', e) for e in diff_patch_etags.values())
    spellings = (
        "application/vnd.github.diff",
        "application/vnd.github.diff;q=0",
        "application/vnd.github.v3.diff",
        "application/vnd.github.diff+json",
        "application/vnd.github.patch",
        "application/vnd.github.patch+json",
    )
    assert len({etags[a] for a in spellings}) == len(spellings)
    assert {a: media_types[a] for a in spellings} == {
        "application/vnd.github.diff": "github.v3; param=diff",
        "application/vnd.github.diff;q=0": "github.v3; param=diff",
        "application/vnd.github.v3.diff": "github.v3; param=diff",
        "application/vnd.github.diff+json": "github.v3; param=diff; format=json",
        "application/vnd.github.patch": "github.v3; param=patch",
        "application/vnd.github.patch+json": "github.v3; param=patch; format=json",
    }


def test_github_commit_representations_name_the_commit_each_ref_stands_for(
    gh_client, gh_admin_h, gh_org, diff_pr
):
    """A branch name, a sha prefix of 5+ characters and the full sha in either case each answer
    every representation with the snapshot commit's, a pull's base sha with the snapshot's under its
    own sha, and the pull's head sha with the pull's own; a 4-char prefix or unknown ref is still
    real's 422, as JSON."""
    c, _, _, pr_num = diff_pr
    repo = f"/github/repos/{gh_org}/diffable"
    sha = c.get(f"{repo}/commits/main", headers=gh_admin_h).json()["sha"]
    pr = c.get(f"{repo}/pulls/{pr_num}", headers=gh_admin_h).json()
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    media = {kind: f"application/vnd.github.{kind}" for kind in ("sha", "diff", "patch")}

    def served(path, kind):
        return c.get(f"{repo}/{path}", headers={**gh_admin_h, "Accept": media[kind]}).text

    diff, patch = served("commits/main", "diff"), served("commits/main", "patch")
    want = {
        **{
            ref: {"sha": sha, "diff": diff, "patch": patch}
            for ref in ("main", sha, sha[:7], sha.upper())
        },
        base: {"sha": base, "diff": diff, "patch": patch.replace(sha, base, 1)},
        head: {
            "sha": head,
            "diff": served(f"pulls/{pr_num}", "diff"),
            "patch": served(f"pulls/{pr_num}", "patch"),
        },
    }
    answers = {}
    for ref in want:
        for kind in media:
            r = c.get(f"{repo}/commits/{ref}", headers={**gh_admin_h, "Accept": media[kind]})
            answers[ref, kind] = (r.status_code, r.headers["content-type"], r.text)
    assert answers == {
        (ref, kind): (200, f"{media[kind]}; charset=utf-8", body)
        for ref, bodies in want.items()
        for kind, body in bodies.items()
    }
    bad = {}
    for media in (
        "application/vnd.github.sha",
        "application/vnd.github.diff",
        "application/vnd.github.patch",
    ):
        for ghost in ("zz-no-such-ref", sha[:4]):
            r = c.get(f"{repo}/commits/{ghost}", headers={**gh_admin_h, "Accept": media})
            bad[media, ghost] = (r.status_code, r.headers["content-type"], r.json()["message"])
    assert bad == {
        (media, ghost): (
            422,
            "application/json; charset=utf-8",
            f"No commit found for SHA: {ghost}",
        )
        for media in (
            "application/vnd.github.sha",
            "application/vnd.github.diff",
            "application/vnd.github.patch",
        )
        for ghost in ("zz-no-such-ref", sha[:4])
    }


@pytest.mark.parametrize(("who", "secret"), [("admin", True), ("outsider@x.com", False)])
def test_github_commit_diff_and_patch_are_acl_scoped(tmp_path, who, secret):
    """A commit's diff and patch carry the private file to the admin and not to the outsider."""
    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "gh-commit-pub",
                "repo": "scoped",
                "subtype": "file",
                "path": "README.md",
                "content": "# public readme\n",
                "author_email": "owner@x.com",
                "visibility": "public",
            },
            {
                "source_type": "github",
                "doc_id": "gh-commit-priv",
                "repo": "scoped",
                "subtype": "file",
                "path": "secret.txt",
                "content": "top-secret-token\n",
                "author_email": "owner@x.com",
                "visibility": "private",
            },
            {
                "source_type": "github",
                "doc_id": "gh-commit-outsider",
                "repo": "scoped",
                "title": "public issue",
                "content": "visible to outsider",
                "author_email": "outsider@x.com",
                "visibility": "public",
                "number": 1,
            },
        ],
    )
    users = yaml.safe_load(s.tokens_path.read_text(encoding="utf-8"))["users"]
    token = (
        s.admin_token if who == "admin" else next(u["token"] for u in users if u["email"] == who)
    )
    seen = {}
    with client_for(s, reload=True) as c:
        admin = {"Authorization": f"Bearer {s.admin_token}"}
        org = c.get("/_meta/users", headers=admin).json()["org"]
        for media in ("application/vnd.github.diff", "application/vnd.github.patch"):
            r = c.get(
                f"/github/repos/{org}/scoped/commits/main",
                headers={"Authorization": f"Bearer {token}", "Accept": media},
            )
            seen[media] = (
                r.status_code,
                "+# public readme\n" in r.text,
                "secret.txt" in r.text,
                "+top-secret-token\n" in r.text,
            )
    assert seen == {
        "application/vnd.github.diff": (200, True, secret, secret),
        "application/vnd.github.patch": (200, True, secret, secret),
    }


def test_github_pull_representation_content_type_echoes_accept(diff_pr):
    """The live measurement beside `_representation_content_type`: pull 7619, version 2022-11-28.
    Parameters are removed, not members with q=0; case and duplicates survive the stable sort.
    """
    c, h, org, num = diff_pr
    served = {}
    for accept, _ in _PULL_CONTENT_TYPE:
        headers = {**{k: v.encode() for k, v in h.items()}, "Accept": accept.encode("latin-1")}
        r = _sent_raw(c, f"/github/repos/{org}/diffable/pulls/{num}", headers)
        body = r.text.startswith("From " if "patch" in accept else "diff --git ")
        served[accept] = (r.status_code, r.headers["content-type"], body)
    assert served == {
        accept: (200, expected + "; charset=utf-8", True) for accept, expected in _PULL_CONTENT_TYPE
    }


@pytest.mark.parametrize(
    "suffix, accept, expected",
    [
        (
            "readme",
            "application/json;q=nan, text/plain;q=0, application/vnd.github.raw;q=0.5",
            "application/vnd.github.raw,application/json,text/plain",
        ),
        (
            "readme",
            "text/plain;q=0, application/json;q=nan, application/vnd.github.raw;q=0.5",
            "application/vnd.github.raw,text/plain,application/json",
        ),
        *[
            (
                "contents/README.md",
                f"application/vnd.github.raw;q=0.5, application/json;q={nan}",
                "application/vnd.github.raw,application/json",
            )
            for nan in ("nan", "NaN", "NAN", '"nan"')
        ],
        (
            "contents/README.md",
            "application/json;q=nan, application/vnd.github.raw;q=0.5, text/plain;q=0",
            "application/json,application/vnd.github.raw,text/plain",
        ),
        (
            "contents/README.md",
            "text/plain;q=0, application/json;q=nan, application/vnd.github.raw;q=0.5",
            "text/plain,application/json,application/vnd.github.raw",
        ),
        (
            "contents/README.md",
            "text/plain;q=0, application/vnd.github.raw;q=0.5, application/json;q=nan",
            "application/vnd.github.raw,text/plain,application/json",
        ),
        (
            "contents/README.md",
            "application/vnd.github.raw;q=0.5, application/json;q=nan, text/plain;q=0",
            "application/vnd.github.raw,application/json,text/plain",
        ),
        (
            "contents/README.md",
            "application/vnd.github.raw;q=0.5, text/plain;q=0, application/json;q=nan",
            "application/vnd.github.raw,text/plain,application/json",
        ),
        (
            "contents/README.md",
            "application/json;q=nan, application/vnd.github.raw;q=0",
            "application/json,application/vnd.github.raw",
        ),
        (
            "contents/README.md",
            "application/vnd.github.raw;q=0, application/json;q=nan",
            "application/vnd.github.raw,application/json",
        ),
        (
            "contents/README.md",
            "application/json;q=nan, text/plain;q=0, application/vnd.github.raw;q=0.5",
            "application/json,application/vnd.github.raw,text/plain",
        ),
        (
            "contents/README.md",
            "application/vnd.github.raw\t, application/json",
            "application/vnd.github.raw,application/json",
        ),
        (
            "contents/README.md",
            "application/vnd.github.raw \t;q=0.5, application/json",
            "application/json,application/vnd.github.raw \t",
        ),
        (
            "readme",
            "application/vnd.github.raw \t;q=0.5, application/json",
            "application/json,application/vnd.github.raw\t",
        ),
        (
            "contents/README.md",
            "application/vnd.github.raw, application/json;q=inf",
            "application/json,application/vnd.github.raw",
        ),
        (
            "contents/README.md",
            "application/vnd.github.v3.raw+json",
            "application/vnd.github.v3.raw+json",
        ),
        (
            "contents/README.md",
            "text/plain;q=0.2, application/vnd.github.raw;q=0.9",
            "application/vnd.github.raw,text/plain",
        ),
        ("contents/README.md", "application/vnd.github.raw,", "application/vnd.github.raw"),
        (
            "contents/README.md",
            "*/*, text/*, application/vnd.github.raw",
            "application/vnd.github.raw,text/*,*/*",
        ),
        ("readme", "application/vnd.github.v3.raw+json", "application/vnd.github.v3.raw+json"),
        (
            "readme",
            "text/plain;q=0.2, application/vnd.github.raw;q=0.9",
            "application/vnd.github.raw,text/plain",
        ),
        ("readme", "application/vnd.github.raw,", "application/vnd.github.raw"),
        (
            "readme",
            "*/*, text/*, application/vnd.github.raw",
            "application/vnd.github.raw,text/*,*/*",
        ),
        (
            "contents/README.md",
            "application/vnd.github.raw;q=0.5, application/json;q=abc",
            "application/json,application/vnd.github.raw",
        ),
        (
            "readme",
            "application/vnd.github.raw;q=0.5, application/json;q=abc",
            "application/vnd.github.raw,application/json",
        ),
        (
            "contents/README.md",
            "application/vnd.github.raw;q=0.5, application/json;q= 0.9",
            "application/json,application/vnd.github.raw",
        ),
        (
            "readme",
            "application/vnd.github.raw;q=0.5, application/json;q= 0.9",
            "application/vnd.github.raw,application/json",
        ),
    ],
)
def test_github_content_raw_type_echoes_accept(
    gh_client, gh_admin_h, gh_org, suffix, accept, expected
):
    """The same measurement beside `_representation_content_type`, on README contents and readme,
    which read a `q` that is no number differently."""
    c, _ = gh_client
    r = c.get(f"/github/repos/{gh_org}/codebase/{suffix}", headers={**gh_admin_h, "Accept": accept})
    assert r.status_code == 200
    assert r.headers["content-type"] == expected + "; charset=utf-8"
    assert r.text == _CODEBASE_README


def test_github_repeated_accept_fields_are_read_together(diff_pr):
    c, h, org, num = diff_pr
    rows = [
        (
            ["application/json", "application/vnd.github.diff"],
            "diff",
            "application/json,application/vnd.github.diff; charset=utf-8",
        ),
        (
            ["application/vnd.github.diff", "application/json"],
            "diff",
            "application/vnd.github.diff,application/json; charset=utf-8",
        ),
        (
            ["application/vnd.github.patch", "application/vnd.github.diff;q=0"],
            "diff",
            "application/vnd.github.patch,application/vnd.github.diff; charset=utf-8",
        ),
        (
            ["*/*;q=0.9", "application/vnd.github.diff;q=0.5"],
            "json",
            "application/json; charset=utf-8",
        ),
        (
            ["application/json\t", "application/vnd.github.diff"],
            "diff",
            "application/json,application/vnd.github.diff; charset=utf-8",
        ),
    ]
    served = {}
    for accepts, kind, content_type in rows:
        response = c.get(
            f"/github/repos/{org}/diffable/pulls/{num}",
            headers=[*h.items(), *(("Accept", value) for value in accepts)],
        )
        prefix = {"diff": "diff --git ", "json": "{"}[kind]
        served[tuple(accepts)] = (
            response.status_code,
            response.headers["content-type"],
            response.text.startswith(prefix),
        )
    assert served == {
        tuple(accepts): (200, content_type, True) for accepts, _, content_type in rows
    }


def test_github_pull_accept_patch_returns_an_mbox_patch(diff_pr, declared_pr):
    """The `patch` media type is a git-am-able mail patch, not the same bytes as `diff`: after the
    subject comes `---`, the diffstat `git format-patch` writes for the diff, and the diff. Each
    stat below is what git 2.56 wrote for the same change, in the diff's own file order."""
    c, h, org, num = diff_pr
    declared = declared_pr[3]
    rows = {
        f"pulls/{num}": (
            "Tighten the run() argv handling",
            " secret/keys.txt | 1 +\n 1 file changed, 1 insertion(+)\n\n",
        ),
        f"pulls/{declared}": (
            "Rename line_1 and document the config",
            " pkg/core.py   | 1 -\n"
            " app.py        | 2 ++\n"
            " pkg/conf.toml | 1 +\n"
            " README.md     | 2 --\n"
            " 4 files changed, 3 insertions(+), 3 deletions(-)\n\n",
        ),
        "commits/main": (
            "Snapshot of diffable",
            " README.md          |  3 +++\n"
            " app.py             |  5 +++++\n"
            " pkg/conf.toml      |  2 ++\n"
            " pkg/core.py        | 30 ++++++++++++++++++++++++++++++\n"
            " pkg/no_newline.cfg |  3 +++\n"
            " secret/keys.txt    |  2 ++\n"
            " 6 files changed, 45 insertions(+)\n"
            " create mode 100644 README.md\n"
            " create mode 100644 app.py\n"
            " create mode 100644 pkg/conf.toml\n"
            " create mode 100644 pkg/core.py\n"
            " create mode 100644 pkg/no_newline.cfg\n"
            " create mode 100644 secret/keys.txt\n\n",
        ),
    }
    served = {}
    for path in rows:
        url = f"/github/repos/{org}/diffable/{path}"
        r = c.get(url, headers={**h, "Accept": "application/vnd.github.patch"})
        diff = c.get(url, headers={**h, "Accept": "application/vnd.github.diff"}).text
        subject = re.search(r"^Subject: \[PATCH\] (.*)$", r.text, re.MULTILINE)
        head = r.text.removesuffix(diff)
        stat = head[head.rindex("\n---\n") + 5 :] if diff and head != r.text else None
        served[path] = (r.status_code, r.text[:5], subject and subject[1], stat)
    assert served == {path: (200, "From ", subject, stat) for path, (subject, stat) in rows.items()}


# (filename, status, additions, deletions) and the diffstat: real's for psf/requests pull 7619,
# spring-boot commit 07a33bd3 and labuladong/fucking-algorithm commit ea12e107 (see `_diffstat`),
# git 2.54's for the added quoted names and git 2.56's for the rest bar `empty.txt`, which git
# lists with a 0: a file with no hunk is not in Backlot's diff, so it is not in the stat either.
_DIFFSTATS = [
    (
        [(".pre-commit-config.yaml", "modified", 1, 1)],
        " .pre-commit-config.yaml | 2 +-\n 1 file changed, 1 insertion(+), 1 deletion(-)\n\n",
    ),
    (
        [
            (
                "buildSrc/src/main/java/org/springframework/boot/build/bom/bomr/version/"
                "ArtifactVersionDependencyVersion.java",
                "modified",
                12,
                5,
            ),
            (
                "buildSrc/src/main/java/org/springframework/boot/build/bom/bomr/version/"
                "MultipleComponentsDependencyVersion.java",
                "modified",
                13,
                0,
            ),
            (
                "buildSrc/src/test/java/org/springframework/boot/build/bom/bomr/"
                "MoveToSnapshotsTests.java",
                "modified",
                27,
                0,
            ),
            (
                "buildSrc/src/test/java/org/springframework/boot/build/bom/bomr/"
                "ReleaseScheduleTests.java",
                "modified",
                1,
                1,
            ),
            (
                "buildSrc/src/test/java/org/springframework/boot/build/bom/bomr/version/"
                "ArtifactVersionDependencyVersionTests.java",
                "modified",
                5,
                0,
            ),
            (
                "buildSrc/src/test/java/org/springframework/boot/build/bom/bomr/version/"
                "MultipleComponentsDependencyVersionTests.java",
                "modified",
                20,
                0,
            ),
            ("buildSrc/src/test/resources/releases.json", "modified", 6, 0),
        ],
        " .../ArtifactVersionDependencyVersion.java     | 17 ++++++++----\n"
        " .../MultipleComponentsDependencyVersion.java  | 13 +++++++++\n"
        " .../build/bom/bomr/MoveToSnapshotsTests.java  | 27 +++++++++++++++++++\n"
        " .../build/bom/bomr/ReleaseScheduleTests.java  |  2 +-\n"
        " ...ArtifactVersionDependencyVersionTests.java |  5 ++++\n"
        " ...tipleComponentsDependencyVersionTests.java | 20 ++++++++++++++\n"
        " buildSrc/src/test/resources/releases.json     |  6 +++++\n"
        " 7 files changed, 84 insertions(+), 6 deletions(-)\n\n",
    ),
    (
        [("notes.md", "added", 1, 0), ("empty.txt", "added", 0, 0)],
        " notes.md | 1 +\n 1 file changed, 1 insertion(+)\n create mode 100644 notes.md\n\n",
    ),
    (
        [("src/a.py", "modified", 0, 1), ("src/b.py", "modified", 0, 2)],
        " src/a.py | 1 -\n src/b.py | 2 --\n 2 files changed, 3 deletions(-)\n\n",
    ),
    (
        [("docs/big.md", "added", 300, 0), ("lib/x.py", "modified", 0, 1)],
        " docs/big.md | 300 ++++++++++++++++++++++++++++++++++++++++++++++++++++\n"
        " lib/x.py    |   1 -\n"
        " 2 files changed, 300 insertions(+), 1 deletion(-)\n"
        " create mode 100644 docs/big.md\n\n",
    ),
    (
        [("a" * 80, "modified", 3, 0)],
        f" ...{'a' * 59} | 3 +++\n 1 file changed, 3 insertions(+)\n\n",
    ),
    (
        [
            ("README.md", "modified", 1, 1),
            ("数据结构系列/dijkstra算法.md", "modified", 1, 0),
            ("算法思维系列/花式遍历.md", "modified", 2, 234),
        ],
        " README.md                                     |   2 +-\n"
        ' .../dijkstra\\347\\256\\227\\346\\263\\225.md"      |   1 +\n'
        ' ...61\\345\\274\\217\\351\\201\\215\\345\\216\\206.md" | 236 +-----------------\n'
        " 3 files changed, 4 insertions(+), 235 deletions(-)\n\n",
    ),
    (
        [('a"b.txt', "added", 1, 0), ("café.txt", "added", 1, 0), ("tab\tx.txt", "added", 1, 0)],
        ' "a\\"b.txt"        | 1 +\n'
        ' "caf\\303\\251.txt" | 1 +\n'
        ' "tab\\tx.txt"      | 1 +\n'
        " 3 files changed, 3 insertions(+)\n"
        ' create mode 100644 "a\\"b.txt"\n'
        ' create mode 100644 "caf\\303\\251.txt"\n'
        ' create mode 100644 "tab\\tx.txt"\n\n',
    ),
]


def test_github_patch_diffstat_is_what_git_format_patch_writes():
    from backlot.routers.github import _diffstat

    served = [
        _diffstat(
            [
                {"filename": name, "status": status, "additions": add, "deletions": dele}
                | ({"patch": "@@"} if add or dele else {})
                for name, status, add, dele in files
            ]
        )
        for files, _ in _DIFFSTATS
    ]
    assert served == [stat for _, stat in _DIFFSTATS]


# (filename, status) and the `diff --git`, `---` and `+++` lines of its diff: real's for the first
# two, in labuladong/fucking-algorithm commit ea12e107 (see `_pr_diff`), git 2.56's for café.txt,
# and git 2.53's for the two names Windows cannot hold.
_DIFF_HEADERS = [
    (
        ("README.md", "modified"),
        ["diff --git a/README.md b/README.md", "--- a/README.md", "+++ b/README.md"],
    ),
    (
        ("数据结构系列/dijkstra算法.md", "modified"),
        [
            r'diff --git "a/\346\225\260\346\215\256\347\273\223\346\236\204\347\263\273\345\210\227'
            r'/dijkstra\347\256\227\346\263\225.md" "b/\346\225\260\346\215\256\347\273\223\346\236'
            r'\204\347\263\273\345\210\227/dijkstra\347\256\227\346\263\225.md"',
            r'--- "a/\346\225\260\346\215\256\347\273\223\346\236\204\347\263\273\345\210\227'
            r'/dijkstra\347\256\227\346\263\225.md"',
            r'+++ "b/\346\225\260\346\215\256\347\273\223\346\236\204\347\263\273\345\210\227'
            r'/dijkstra\347\256\227\346\263\225.md"',
        ],
    ),
    (
        ("café.txt", "added"),
        [
            r'diff --git "a/caf\303\251.txt" "b/caf\303\251.txt"',
            "--- /dev/null",
            r'+++ "b/caf\303\251.txt"',
        ],
    ),
    (
        ('a"b.txt', "modified"),
        [r'diff --git "a/a\"b.txt" "b/a\"b.txt"', r'--- "a/a\"b.txt"', r'+++ "b/a\"b.txt"'],
    ),
    (
        ("tab\tx.txt", "modified"),
        [r'diff --git "a/tab\tx.txt" "b/tab\tx.txt"', r'--- "a/tab\tx.txt"', r'+++ "b/tab\tx.txt"'],
    ),
]


def test_github_diff_quotes_names_as_git_does():
    from backlot.routers.github import _pr_diff

    served = []
    for (name, status), _ in _DIFF_HEADERS:
        diff = _pr_diff(
            [
                {
                    "filename": name,
                    "status": status,
                    "sha": "1" * 40,
                    "patch": "@@ -1 +1,2 @@\n a\n+b",
                }
            ],
            "0" * 40,
        )
        served.append(
            [line for line in diff.split("\n") if line.startswith(("diff ", "--- ", "+++ "))]
        )
    assert served == [lines for _, lines in _DIFF_HEADERS]


# What api.github.com served for each `Accept` beside a raw at 2022-11-28: the raw bytes on the
# routes each value names, the JSON envelope on the others (see `_wildcard_leads`).
_RAW_BESIDE_A_WILDCARD = {
    "*/*;q=0.9, application/vnd.github.raw;q=0.5": (),
    "application/vnd.github.raw;q=0.5, */*;q=0.9": (),
    "*/*;q=0.9x, application/vnd.github.raw;q=0.5": (),
    "*/*;q=0.5, application/vnd.github.raw;q=0.5": ("contents", "readme", "blob"),
    "application/json;q=0.9, application/vnd.github.raw;q=0.5": ("contents", "readme", "blob"),
    "text/html, */*;q=0.9, application/vnd.github.raw;q=0.5": ("contents", "readme", "blob"),
    "*;q=0.9, application/vnd.github.raw;q=0.5": ("contents", "readme", "blob"),
    "*/*;q=abc, application/vnd.github.raw;q=0.5": ("readme", "blob"),
}


def test_github_raw_selection_respects_a_heavier_global_wildcard(gh_client, gh_admin_h, gh_org):
    c, _ = gh_client
    sha = hashlib.sha1(_MAIN_PY.encode()).hexdigest()
    routes = {
        "contents": ("contents/src/main.py", _MAIN_PY),
        "readme": ("readme", _CODEBASE_README),
        "blob": (f"git/blobs/{sha}", _MAIN_PY),
    }
    served = {}
    for accept in _RAW_BESIDE_A_WILDCARD:
        for route, (path, body) in routes.items():
            h = {**gh_admin_h, "Accept": accept}
            r = c.get(f"/github/repos/{gh_org}/codebase/{path}", headers=h)
            if r.status_code != 200:
                served[accept, route] = r.status_code
            elif r.text == body:
                served[accept, route] = "raw"
            else:
                envelope = base64.b64decode(r.json()["content"]).decode()
                served[accept, route] = "json" if envelope == body else envelope[:20]
    assert served == {
        (accept, route): "raw" if route in raw_on else "json"
        for accept, raw_on in _RAW_BESIDE_A_WILDCARD.items()
        for route in routes
    }


def test_github_oversized_patch_is_omitted_from_json_but_kept_in_the_diff(diff_pr, monkeypatch):
    """`patch` being omitted is a limit on the JSON file object, not on the diff — real GitHub's
    `.diff` still carries the hunks. Applying the cap when the hunk is BUILT left the diff with a
    `diff --git` header and no body, which real git rejects as garbage rather than as a diff."""
    from backlot.routers import github as gh

    c, h, org, num = diff_pr
    monkeypatch.setattr(gh, "PATCH_MAX_BYTES", 1)  # every patch counts as oversized
    files = c.get(f"/github/repos/{org}/diffable/pulls/{num}/files", headers=h).json()
    assert files and all("patch" not in f for f in files)
    # ...but the counts still describe the change, and the diff still carries the hunks
    assert any(f["additions"] or f["deletions"] for f in files)
    diff = c.get(
        f"/github/repos/{org}/diffable/pulls/{num}",
        headers={**h, "Accept": "application/vnd.github.diff"},
    ).text
    assert "@@ " in diff


def test_github_diff_never_emits_a_file_header_with_no_body(tmp_path):
    """A `diff --git` header with nothing after it is not an empty diff — real git calls it garbage
    and refuses the whole patch, so a file with no hunk at all is left out instead."""
    import shutil
    import subprocess

    from backlot.routers.github import _pr_diff

    diff = _pr_diff(
        [
            {"sha": "a" * 40, "filename": "nohunk.bin", "status": "modified"},
            {
                "sha": "b" * 40,
                "filename": "ok.txt",
                "status": "added",
                "patch": "@@ -0,0 +1,1 @@\n+hello\n",
            },
        ],
        "c" * 40,
    )
    assert "nohunk.bin" not in diff and "ok.txt" in diff
    if shutil.which("git") is None:  # pragma: no cover
        pytest.skip("git not available")
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=wt, check=True)
    (wt / "ok.txt").write_text("hello\n", encoding="utf-8")
    (wt / "pr.diff").write_text(diff, encoding="utf-8")
    r = subprocess.run(
        ["git", "apply", "--reverse", "--check", "pr.diff"],
        cwd=wt,
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
    )
    assert r.returncode == 0, r.stderr


def test_github_diff_ends_header_paths_containing_spaces_with_a_tab():
    from backlot.routers.github import _pr_diff

    diff = _pr_diff(
        [
            {
                "sha": "a" * 40,
                "filename": "docs/Release Notes.md",
                "status": "modified",
                "patch": "@@ -1 +1 @@\n-old\n+new\n",
            },
            {
                "sha": "b" * 40,
                "filename": "new guide.md",
                "status": "added",
                "patch": "@@ -0,0 +1 @@\n+hi\n",
            },
            {
                "sha": "c" * 40,
                "filename": "README.md",
                "status": "modified",
                "patch": "@@ -1 +1 @@\n-a\n+b\n",
            },
            {
                "sha": "e" * 40,
                "filename": "sp ace\u00e9.md",
                "status": "modified",
                "patch": "@@ -1 +1 @@\n-a\n+b\n",
            },
        ],
        "d" * 40,
    )
    header_lines = [
        line for line in diff.splitlines() if line.startswith(("diff --git ", "--- ", "+++ "))
    ]
    assert header_lines == [
        "diff --git a/docs/Release Notes.md b/docs/Release Notes.md",
        "--- a/docs/Release Notes.md\t",
        "+++ b/docs/Release Notes.md\t",
        "diff --git a/new guide.md b/new guide.md",
        "--- /dev/null",
        "+++ b/new guide.md\t",
        "diff --git a/README.md b/README.md",
        "--- a/README.md",
        "+++ b/README.md",
        'diff --git "a/sp ace\\303\\251.md" "b/sp ace\\303\\251.md"',
        '--- "a/sp ace\\303\\251.md"\t',
        '+++ "b/sp ace\\303\\251.md"\t',
    ]


# --- a corpus-declared changeset: `changed_paths` ---------------------------------------


def test_github_declared_changeset_is_what_the_corpus_said(declared_pr):
    """With `changed_paths` the changeset is what the corpus says it is — same order, all of them,
    not the deterministic pick and not capped at three — and the pull object's counts follow it.

    Every declared file is `modified`: a corpus naming a path says the pull CHANGED a file the repo
    already has, and reporting it as `added` would claim the pull created it, which is more than the
    corpus said. A synthesized changeset still varies, so `added` stays exercisable."""
    c, h, org, num = declared_pr
    files = c.get(f"/github/repos/{org}/diffable/pulls/{num}/files", headers=h).json()
    assert [f["filename"] for f in files] == [
        "pkg/core.py",
        "app.py",
        "pkg/conf.toml",
        "README.md",
    ]
    assert {f["status"] for f in files} == {"modified"}

    pull = c.get(f"/github/repos/{org}/diffable/pulls/{num}", headers=h).json()
    assert pull["changed_files"] == len(files) == 4
    assert pull["additions"] == sum(f["additions"] for f in files)
    assert pull["deletions"] == sum(f["deletions"] for f in files)


def test_github_declared_path_the_caller_cannot_see_is_dropped(
    gh_client, gh_admin_h, gh_user_tokens, gh_org
):
    """A declared path is still ACL-resolved: declaring a file does not publish its name. Stronger
    than the same check on a synthesized changeset, which might not have picked the restricted file
    at all."""
    c, _ = gh_client
    from backlot import synth

    num = synth.github_number("gh-diff-pr-restricted")
    bob = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}  # not in 'people'
    url = f"/github/repos/{gh_org}/diffable/pulls/{num}/files"
    assert [f["filename"] for f in c.get(url, headers=gh_admin_h).json()] == [
        "app.py",
        "secret/keys.txt",
    ]
    assert [f["filename"] for f in c.get(url, headers=bob).json()] == ["app.py"]
    # the pull object's counts follow the CALLER's view, not the corpus's declaration
    pull = c.get(f"/github/repos/{gh_org}/diffable/pulls/{num}", headers=bob).json()
    assert pull["changed_files"] == 1


def test_github_declared_paths_are_resolved_and_deduplicated(tmp_path):
    """A path naming no file in the repo cannot be diffed, so it is skipped rather than emitted as a
    file with no content — indistinguishable from an ACL-hidden one at this layer, which is why both
    behave the same way. A path named twice would put the same file in the diff twice, which
    `git apply` refuses outright."""
    from backlot.routers.github import _pr_files

    def files_for(changed_paths):
        s = tiny_corpus(
            tmp_path / str(abs(hash(tuple(changed_paths)))),
            [
                {
                    "source_type": "github",
                    "doc_id": "f1",
                    "repo": "r",
                    "subtype": "file",
                    "path": "real.py",
                    "title": "real.py",
                    "content": "a\nb\nc\n",
                    "author_email": "a@x.com",
                },
                {
                    "source_type": "github",
                    "doc_id": "p1",
                    "repo": "r",
                    "subtype": "pull_request",
                    "title": "PR",
                    "content": "body",
                    "author_email": "a@x.com",
                    "changed_paths": changed_paths,
                },
            ],
        )
        conn = store.connect_ro(s.db_path)
        row = _gh_row(conn, "PR")
        return [f["filename"] for f in _pr_files(conn, "org", "r", row, "http://m/github")]

    assert files_for(["real.py", "typo.py"]) == ["real.py"]
    assert files_for(["real.py", "real.py"]) == ["real.py"]


def test_github_pull_files_paginates(declared_pr):
    """Real GitHub paginates the changed-file list; a client's paging loop over it is only
    exercisable if Backlot emits the Link header — and a synthesized changeset caps at three files,
    so a declared one is what makes a second page reachable at all."""
    c, h, org, num = declared_pr
    url = f"/github/repos/{org}/diffable/pulls/{num}/files"
    first = c.get(url, headers=h, params={"per_page": 2, "page": 1})
    assert [f["filename"] for f in first.json()] == ["pkg/core.py", "app.py"]
    assert 'rel="next"' in first.headers.get("Link", "")
    second = c.get(url, headers=h, params={"per_page": 2, "page": 2})
    assert [f["filename"] for f in second.json()] == ["pkg/conf.toml", "README.md"]
    assert 'rel="next"' not in second.headers.get("Link", "")

    unpaged = c.get(url, headers=h).json()
    walked, page = [], 1
    while True:
        r = c.get(url, headers=h, params={"per_page": 3, "page": page})
        walked += r.json()
        if 'rel="next"' not in r.headers.get("Link", ""):
            break
        page += 1
    assert walked == unpaged


# --- line-anchored review comments ---------------------------------------


def test_github_pull_review_comments_are_served(declared_pr):
    """The real API's shape, anchored where the corpus said. `diff_hunk` comes from the corpus when
    it supplied one and is otherwise derived from the file's own snapshot, the same principle as the
    changeset; `position` indexes INTO that hunk, so the row it selects is the commented line."""
    c, h, org, num = declared_pr
    body = c.get(f"/github/repos/{org}/diffable/pulls/{num}/comments", headers=h).json()
    assert [(x["path"], x["line"]) for x in body] == [("pkg/core.py", 4), ("app.py", None)]

    derived = body[0]
    assert derived["body"] == "this line should be a constant"
    assert derived["side"] == "RIGHT" and derived["commit_id"]
    assert derived["user"]["login"] == "ava"
    assert derived["pull_request_url"].endswith(f"/pulls/{num}")
    assert derived["html_url"].endswith(f"#discussion_r{derived['id']}")
    assert derived["diff_hunk"].startswith("@@ ")
    assert "line_4 = 4" in derived["diff_hunk"]  # real content from the file, around line 4
    rows = derived["diff_hunk"].split("\n")
    assert rows[derived["position"]].lstrip(" +") == "line_4 = 4"

    explicit = body[1]
    assert explicit["diff_hunk"] == "@@ -1,2 +1,3 @@\n import sys\n"  # corpus wins
    # a file-level comment has no line to index into the hunk with
    assert explicit["position"] is None and explicit["subject_type"] == "file"


def test_github_pull_review_comments_are_a_separate_resource(gh_client, gh_admin_h, gh_org):
    """A pull with none answers `[]` — the collection is a real resource, and a 404
    return aborts any client that renders a pull from its four sub-resources. A non-pull has no such
    resource at all, and the anchored comments must never leak into the conversation endpoint."""
    c, _ = gh_client
    from backlot import synth

    pr_num = synth.github_number("gh-pr-1")  # a PR with no anchored comments
    r = c.get(f"/github/repos/{gh_org}/gateway/pulls/{pr_num}/comments", headers=gh_admin_h)
    assert r.status_code == 200 and r.json() == []

    issue_num = synth.github_number("gh-issue-1")  # an issue, not a PR
    assert (
        c.get(
            f"/github/repos/{gh_org}/gateway/pulls/{issue_num}/comments", headers=gh_admin_h
        ).status_code
        == 404
    )

    declared = synth.github_number("gh-diff-pr-declared")
    convo = c.get(
        f"/github/repos/{gh_org}/diffable/issues/{declared}/comments", headers=gh_admin_h
    ).json()
    assert [x["body"] for x in convo] == ["conversation, not anchored"]
    assert all("path" not in x for x in convo)


def test_github_comment_by_id_refuses_what_its_collection_would_not_serve(
    gh_client, gh_admin_h, gh_user_tokens, gh_org
):
    """A comment's own `url` is a second way to reach it, so it has to refuse everything the
    collection refuses — otherwise it is a way around the list's ACL and its two-resource split.

    404 for all of it: a comment of the other kind, one under the wrong repo, and one anchored to a
    file the caller cannot read must be indistinguishable from one that does not exist."""
    c, _ = gh_client
    from backlot import synth

    num = synth.github_number("gh-diff-pr-declared")
    review = c.get(f"/github/repos/{gh_org}/diffable/pulls/{num}/comments", headers=gh_admin_h)
    rc_id = review.json()[0]["id"]
    convo = c.get(f"/github/repos/{gh_org}/diffable/issues/{num}/comments", headers=gh_admin_h)
    ic_id = convo.json()[0]["id"]

    # each id resolves under its own kind...
    assert (
        c.get(f"/github/repos/{gh_org}/diffable/pulls/comments/{rc_id}", headers=gh_admin_h).json()[
            "path"
        ]
        == "pkg/core.py"
    )
    assert (
        c.get(
            f"/github/repos/{gh_org}/diffable/issues/comments/{ic_id}", headers=gh_admin_h
        ).json()["body"]
        == "conversation, not anchored"
    )
    # ...and nowhere else: not as the other kind, not under another repo
    for url in (
        f"/github/repos/{gh_org}/diffable/issues/comments/{rc_id}",
        f"/github/repos/{gh_org}/diffable/pulls/comments/{ic_id}",
        f"/github/repos/{gh_org}/codebase/pulls/comments/{rc_id}",
        f"/github/repos/{gh_org}/diffable/pulls/comments/999999",
    ):
        assert c.get(url, headers=gh_admin_h).status_code == 404, url

    # a review comment anchored to a people-only file: the collection drops it for bob, so by-id
    # must too
    unres = synth.github_number("gh-diff-pr-unresolvable")
    hidden = next(
        x
        for x in c.get(
            f"/github/repos/{gh_org}/diffable/pulls/{unres}/comments", headers=gh_admin_h
        ).json()
        if x["path"] == "secret/keys.txt"
    )
    bob = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}
    by_id = f"/github/repos/{gh_org}/diffable/pulls/comments/{hidden['id']}"
    assert c.get(by_id, headers=gh_admin_h).status_code == 200
    assert c.get(by_id, headers=bob).status_code == 404


def test_github_comment_ids_are_unique_even_when_the_seed_collides(tmp_path, monkeypatch):
    """A comment's `id` is ASSIGNED at import, not hashed at serve time.

    A hash alone collides by the birthday bound — ~4% at 27k comments, certain by 500k — and two
    comments sharing an id means one comment's `url` returns the other's body. The seed is probed
    until free, so the ids are unique however badly it collides. Forced here by collapsing the seed
    to a single value, since a real collision needs ~100k comments to be likely.

    Re-importing the same corpus does NOT keep the ids it assigned, and the second half pins what
    happens instead: an append into a source whose keys are probed is REFUSED unless the record
    states its own identity. Nothing is left to recognise a row by, so the alternative is adding it
    a second time in silence."""
    from backlot.importer import byo

    monkeypatch.setattr(byo.synth, "github_comment_id", lambda cid: 7)  # every seed collides
    settings = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "p1",
                "repo": "r",
                "subtype": "pull_request",
                "title": "PR",
                "content": "body",
                "author_email": "a@x.com",
                "comments": [{"content": f"c{i}", "author_email": "a@x.com"} for i in range(5)],
            }
        ],
    )
    monkeypatch.undo()

    conn = store.connect_ro(settings.db_path)
    served = [r["id"] for r in conn.execute("SELECT id FROM github_comments")]
    assert len(served) == 5 and len(set(served)) == 5 and all(served)
    for sid in served:  # each still resolves to its own comment
        assert store.get_github_comment(conn, sid)["id"] == sid
    conn.close()

    with pytest.raises(SystemExit) as e:
        byo.load(settings.data_dir / "corpus.jsonl", settings, reset=False)
    assert "must carry `number`" in str(e.value)
    # ...and nothing was written by the refused append.
    conn = store.connect_ro(settings.db_path)
    assert sorted(r["id"] for r in conn.execute("SELECT id FROM github_comments")) == sorted(served)
    conn.close()


def test_github_comment_counts_match_the_lists_they_describe(
    gh_client, gh_admin_h, gh_user_tokens, gh_org
):
    """`comments` counts the conversation and `review_comments` the anchored ones, as real GitHub
    reports them — one number covering both would contradict whichever list you fetched.

    `review_comments` counts what the LIST returns, which drops a comment anchored to a file the
    caller cannot read: counting the raw rows made the two contradict each other, never terminated a
    client paging until it had that many, and leaked that a hidden file carries a comment.

    `sort=comments` orders by that same served count, so a row sits where its own numbers put it."""
    c, _ = gh_client
    from backlot import synth

    num = synth.github_number("gh-diff-pr-declared")
    pull = c.get(f"/github/repos/{gh_org}/diffable/pulls/{num}", headers=gh_admin_h).json()
    assert pull["comments"] == 1 and pull["review_comments"] == 2
    issue = c.get(f"/github/repos/{gh_org}/diffable/issues/{num}", headers=gh_admin_h).json()
    assert issue["comments"] == 1  # the issue view counts the conversation only

    # 'gone/x.py' is in no tree and 'secret/keys.txt' is people-only, so the count has to shrink
    # with the list — differently for each caller
    unres = synth.github_number("gh-diff-pr-unresolvable")
    bob = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}
    for headers, expected in ((gh_admin_h, ["app.py", "secret/keys.txt"]), (bob, ["app.py"])):
        body = c.get(f"/github/repos/{gh_org}/diffable/pulls/{unres}/comments", headers=headers)
        obj = c.get(f"/github/repos/{gh_org}/diffable/pulls/{unres}", headers=headers).json()
        assert [x["path"] for x in body.json()] == expected
        assert obj["review_comments"] == len(expected)

    # The listing orders by the count the caller is SERVED. When the key counted the raw rows, the
    # comment on `secret/keys.txt` counted for everyone: bob's `sort=comments&direction=asc` put
    # the unresolvable pull ahead of the declared one, two rows whose own counts then DESCENDED
    # 3, 1, and that position was where a hidden file's comment still showed.
    for headers, tail in ((gh_admin_h, [(unres, 2), (num, 3)]), (bob, [(unres, 1), (num, 3)])):
        rows = c.get(
            f"/github/repos/{gh_org}/diffable/issues",
            params={"sort": "comments", "direction": "asc", "per_page": 100},
            headers=headers,
        ).json()
        served = [
            (
                r["number"],
                r["comments"]
                + c.get(f"/github/repos/{gh_org}/diffable/pulls/{r['number']}", headers=headers)
                .json()
                .get("review_comments", 0),
            )
            for r in rows
        ]
        counts = [n for _, n in served]
        assert counts == sorted(counts), counts
        assert served[-2:] == tail


def test_hunk_position_indexes_into_the_hunk():
    """`position` and `line` are different numbers on real GitHub — the row's offset within the diff
    hunk versus the line in the file — and a client resolving a comment against a diff uses the
    former. They coincide only for a hunk starting at line 1 with nothing removed above, so this
    pins the distinction on a hunk where they cannot."""
    from backlot.routers.github import _hunk_around, _hunk_position

    hunk = "@@ -8,4 +10,5 @@\n ctx_a\n-gone\n+added\n ctx_b\n ctx_c\n"
    #        new-side lines:      10       (none)  11      12      13
    assert _hunk_position(hunk, 10) == 1
    assert _hunk_position(hunk, 11) == 3  # offset 2 is the removed row, which has no new-side line
    assert _hunk_position(hunk, 13) == 5
    assert _hunk_position(hunk, 99) is None  # outside the hunk
    assert _hunk_position(hunk, None) is None  # a file-level comment
    assert _hunk_position("not a hunk", 10) is None

    # git's `\ No newline at end of file` is a hunk row but NOT a line of the file. Counting it as
    # one let a line past the end of the file resolve to the marker's own offset.
    unterminated = _hunk_around({"content": "alpha\nbeta\ngamma"}, 3)
    assert "\\ No newline at end of file" in unterminated
    assert _hunk_position(unterminated, 3) == 3  # the real last line
    assert _hunk_position(unterminated, 4) is None  # past the end — must not land on the marker


def test_github_emitted_urls_are_fetchable(gh_client, gh_admin_h, gh_org):
    """Every absolute URL Backlot puts in a response has to be one Backlot accepts back — SDK
    clients complete objects lazily by following them (see `_api_base`). Now that a wrong owner
    404s, an emitted URL built from a different notion of the org would be a dead link, and the
    builders do not all read the org from the same place.

    Includes a comment's own `url`, whose route has to be registered ahead of
    `…/pulls/{number}/comments` or the literal `comments` is parsed as a pull number instead."""
    c, _ = gh_client
    from backlot import synth

    num = synth.github_number("gh-diff-pr-declared")
    seen = []
    search = c.get("/github/search/issues", headers=gh_admin_h, params={"q": "argv"}).json()
    assert search["items"], "need a search hit to check the URLs it emits"
    seen += [search["items"][0][k] for k in ("url", "repository_url", "comments_url")]
    pull = c.get(f"/github/repos/{gh_org}/diffable/pulls/{num}", headers=gh_admin_h).json()
    # `repository_url` is not among these: it is an issue field, and a pull does not carry it.
    seen += [pull[k] for k in ("url", "issue_url", "comments_url")]
    # the hypermedia a pull gained with its own field set — a template is not a URL, so
    # `review_comment_url` is expanded the way a client would rather than fetched verbatim.
    seen += [pull[k] for k in ("commits_url", "review_comments_url", "statuses_url")]
    # `_links` minus the two forms this check cannot make: `html` names github.com, which Backlot
    # does not serve at all (like `diff_url`/`clone_url`), and `review_comment` is a template.
    # Everything else is a route here, and is expected to answer.
    api_prefix = pull["url"].split("/repos/")[0]
    followable = [
        v["href"]
        for v in pull["_links"].values()
        if v["href"].startswith(api_prefix) and "{" not in v["href"]
    ]
    assert len(followable) == len(pull["_links"]) - 2, sorted(pull["_links"])
    seen += followable
    files = c.get(f"/github/repos/{gh_org}/diffable/pulls/{num}/files", headers=gh_admin_h).json()
    seen.append(files[0]["contents_url"])
    review = c.get(f"/github/repos/{gh_org}/diffable/pulls/{num}/comments", headers=gh_admin_h)
    seen += [review.json()[0]["pull_request_url"], review.json()[0]["url"]]
    convo = c.get(f"/github/repos/{gh_org}/diffable/issues/{num}/comments", headers=gh_admin_h)
    seen.append(convo.json()[0]["url"])
    # A template is not a URL, so each is expanded the way a client would — that is the only form a
    # caller can actually follow, and an unexpanded one would pass this check while helping nobody.
    repo = c.get(f"/github/repos/{gh_org}/diffable", headers=gh_admin_h).json()
    seen += [
        pull["review_comment_url"].replace("{/number}", f"/{review.json()[0]['id']}"),
        repo["pulls_url"].replace("{/number}", f"/{num}"),
        repo["issues_url"].replace("{/number}", f"/{num}"),
        repo["issue_comment_url"].replace("{/number}", f"/{convo.json()[0]['id']}"),
        repo["contents_url"].replace("{+path}", "app.py"),
        repo["trees_url"].replace("{/sha}", "/main"),
        repo["blobs_url"].replace("{/sha}", "/" + files[0]["sha"]),
        repo["branches_url"].replace("{/branch}", "/main"),
        repo["branches_url"].replace("{/branch}", ""),
        repo["tags_url"],
        repo["commits_url"].replace("{/sha}", "/" + pull["head"]["sha"]),
        repo["statuses_url"].replace("{sha}", pull["head"]["sha"]),
        repo["collaborators_url"].replace("{/collaborator}", ""),
        repo["teams_url"],
    ]
    tree = c.get(
        f"/github/repos/{gh_org}/diffable/git/trees/main",
        headers=gh_admin_h,
        params={"recursive": 1},
    ).json()
    seen += [tree["url"], next(e["url"] for e in tree["tree"] if e["type"] == "blob")]

    for url in seen:
        path = url.split("/github", 1)[1]
        r = c.get(f"/github{path}", headers=gh_admin_h)
        assert r.status_code == 200, f"emitted a dead URL: {url} -> {r.status_code}"


# --- git trees: the real truncation cap ----------------------------------


def test_github_tree_truncates_at_the_real_caps(gh_client, gh_admin_h, gh_org, monkeypatch):
    """Real GitHub caps a recursive tree (100k entries / 7 MB) and sets `truncated: true`; a server
    that can never set it leaves a client's truncation-handling path untested.

    (The un-truncated case is already asserted by test_github_tree_recursive.)"""
    from backlot.routers import github as gh

    c, _ = gh_client
    url = f"/github/repos/{gh_org}/codebase/git/trees/main"
    full = c.get(url, headers=gh_admin_h, params={"recursive": "1"}).json()["tree"]

    monkeypatch.setattr(gh, "TREE_MAX_ENTRIES", 2)
    body = c.get(url, headers=gh_admin_h, params={"recursive": "1"}).json()
    assert body["truncated"] is True and len(body["tree"]) == 2
    monkeypatch.undo()

    # the byte cap is the only branch that trims entry by entry
    monkeypatch.setattr(gh, "TREE_MAX_BYTES", len(json.dumps(full)) // 2)
    body = c.get(url, headers=gh_admin_h, params={"recursive": "1"}).json()
    assert body["truncated"] is True
    assert 0 < len(body["tree"]) < len(full)
    assert body["tree"] == full[: len(body["tree"])]  # a prefix, not a resampling


# --- OpenAPI enrichment: github response fidelity ------------------------------------------


def test_github_list_issues_documents_its_filters(client):
    op = client.get("/openapi.json").json()["paths"]["/github/repos/{owner}/{repo}/issues"]["get"]
    params = {p["name"]: p for p in op.get("parameters", [])}
    assert "state" in params and {"page", "per_page"} <= set(params)
    assert params["state"]["schema"].get("default") == "open"
    # `labels` as GitHub's OpenAPI description declares it
    assert params["labels"]["description"] == (
        "A list of comma separated label names. Example: `bug,ui,@high`"
    )
    assert params["labels"]["schema"]["type"] == "string"


def test_github_the_statuses_listing_declares_the_page_parameters_real_accepts(client):
    """`/statuses/{sha}` answers `[]` on every page on both sides, so its page parameters change no
    body a client can read — they change the contract, which is what `backlot mcp` hands an agent as
    a tool. Real accepts them: measured on api.github.com on 2026-09-04, a `kubernetes/kubernetes`
    pull head at `?per_page=1` answers one status with a `Link` carrying `rel="next"`. GitHub's
    published OpenAPI declares this legacy route not at all, so no baseline entry covers it and the
    contract is the only place the divergence shows.
    """
    path = "/github/repos/{owner}/{repo}/statuses/{sha}"
    op = client.get("/openapi.json").json()["paths"][path]["get"]
    assert {"page", "per_page"} <= {p["name"] for p in op.get("parameters", [])}


# A search route, the `q` and `search_type` sent to it (None for none), and the members its answer
# carries after `items`: `search_type`, then `lexical_fallback_reason`.
_SEARCH_ENVELOPES = [
    ("code", "extension:md", None, []),
    ("issues", "is:issue", None, ["lexical"]),
    ("issues", "is:pr", None, ["lexical"]),
    ("issues", "no-matching-issue-lexical-search", None, ["lexical"]),
    ("issues", "is:issue timeout", "semantic", ["semantic"]),
    ("issues", "is:issue timeout", "hybrid", ["hybrid"]),
    ("issues", "type:issue timeout", "hybrid", ["hybrid"]),
    ("issues", 'is:issue label:"Feature Request" timeout', "semantic", ["semantic"]),
    ("issues", "is:issue timeout or connection", "semantic", ["semantic"]),
    ("issues", "is:issue -is:pr timeout", "semantic", ["semantic"]),
    ("issues", "is:issue -type:pr timeout", "semantic", ["semantic"]),
    # a value real does not know, or knows in another case, asks for nothing
    ("issues", "is:issue timeout", "lexical", ["lexical"]),
    ("issues", "is:issue timeout", "SEMANTIC", ["lexical"]),
    ("issues", "is:issue timeout", "bogus", ["lexical"]),
    ("issues", "is:issue timeout", "", ["lexical"]),
    ("issues", "is:issue", "semantic", ["lexical", ["no_text_terms"]]),
    ("issues", "is:issue", "hybrid", ["lexical", ["no_text_terms"]]),
    ("issues", "is:pr", "semantic", ["lexical", ["no_text_terms", "non_issue_target"]]),
    ("issues", "is:pr timeout", "semantic", ["lexical", ["non_issue_target"]]),
    ("issues", "timeout", "hybrid", ["lexical", ["non_issue_target"]]),
    ("issues", "is:ISSUE timeout", "semantic", ["lexical", ["non_issue_target"]]),
    ("issues", "is:issue type:pr timeout", "hybrid", ["lexical", ["non_issue_target"]]),
    ("issues", "-is:issue timeout", "semantic", ["lexical", ["non_issue_target"]]),
    ("issues", 'is:issue "timeout"', "hybrid", ["lexical", ["quoted_text"]]),
    ("issues", 'is:issue "timeout', "semantic", ["lexical", ["quoted_text"]]),
    ("issues", 'is:pr "timeout"', "hybrid", ["lexical", ["quoted_text", "non_issue_target"]]),
    (
        "issues",
        "is:issue timeout OR connection",
        "semantic",
        ["lexical", ["or_boolean_not_supported"]],
    ),
    (
        "issues",
        "is:pr timeout OR connection",
        "semantic",
        ["lexical", ["non_issue_target", "or_boolean_not_supported"]],
    ),
    (
        "issues",
        'is:issue "timeout" OR connection',
        "semantic",
        ["lexical", ["quoted_text", "or_boolean_not_supported"]],
    ),
]


def test_github_search_envelope_members_and_their_order_match_real(client, admin_h, monkeypatch):
    """Issue search sends `search_type` after `items`, and after it the reasons a `semantic` or
    `hybrid` search was answered with a lexical one, where it was; code search sends neither. Each
    issue row with a `search_type` is an answer api.github.com gave to the same `q` beside
    `repo:psf/requests` (`_lexical_fallback_reason` carries the measurement)."""
    from backlot.routers import github as gh

    # more searches than real's minute holds
    monkeypatch.setattr(gh.get_settings(), "github_enforce_rate_limits", False)
    envelope = ["total_count", "incomplete_results", "items"]
    tail = ["search_type", "lexical_fallback_reason"]
    expected, answered = [], []
    for route, q, sent, values in _SEARCH_ENVELOPES:
        params = {"q": q} if sent is None else {"q": q, "search_type": sent}
        response = client.get(f"/github/search/{route}", params=params, headers=admin_h)
        assert response.status_code == 200, params
        body = response.json()
        expected.append((route, q, sent, envelope + tail[: len(values)], values))
        answered.append((route, q, sent, list(body), list(body.values())[3:]))
    assert answered == expected


# A query sent to `/search/issues`, and the query of the `next` url its answer links.
_SEARCH_NEXT_QUERIES = [
    ("q=repo:diffable+is:pr&per_page=1", "q=repo%3Adiffable+is%3Apr&per_page=1&page=2"),
    (
        "q=repo:diffable+is:pr&per_page=1&search_type=semantic",
        "q=repo%3Adiffable+is%3Apr&per_page=1&search_type=semantic&page=2",
    ),
    (
        "search_type=hybrid&q=repo:diffable+is:pr&per_page=1",
        "search_type=hybrid&q=repo%3Adiffable+is%3Apr&per_page=1&page=2",
    ),
    (
        "q=repo:diffable+is:pr&search_type=&per_page=1",
        "q=repo%3Adiffable+is%3Apr&search_type=&per_page=1&page=2",
    ),
    (
        "q=repo:diffable+is:pr&search_type=semantic&search_type=lexical&per_page=1",
        "q=repo%3Adiffable+is%3Apr&search_type=lexical&per_page=1&page=2",
    ),
    (
        "page=1&per_page=1&search_type=hybrid&q=repo:diffable+is:pr",
        "page=2&per_page=1&search_type=hybrid&q=repo%3Adiffable+is%3Apr",
    ),
]


def test_github_issue_search_page_urls_carry_the_query_as_sent(gh_client, gh_admin_h):
    """A client that follows `next` stays in the search it asked for (`_search_paged`)."""
    c, _ = gh_client
    answered = []
    for sent, _ in _SEARCH_NEXT_QUERIES:
        r = c.get(f"/github/search/issues?{sent}", headers=gh_admin_h)
        answered.append((sent, _link_rels(r.headers["Link"])["next"].partition("?")[2]))
    assert answered == _SEARCH_NEXT_QUERIES


def test_github_issue_search_schema_requires_search_type(client):
    spec = client.get("/openapi.json").json()
    schema = spec["components"]["schemas"]["GitHubIssueSearch"]
    assert "search_type" in schema["required"]
    assert schema["properties"]["search_type"]["type"] == "string"


def test_github_responses_unchanged_by_enrichment(client, admin_h):
    # Fidelity guard: the rich issue field set must survive query-param + response_model enrichment.
    body = client.get("/github/search/issues", params={"q": "is:issue"}, headers=admin_h).json()
    assert body["items"], "SAMPLE should have github issues"
    item = body["items"][0]
    for key in (
        "id",
        "node_id",
        "number",
        "title",
        "body",
        "state",
        "user",
        "labels",
        "assignees",
        "milestone",
        "comments",
        "reactions",
        "author_association",
        "created_at",
        "updated_at",
        "html_url",
        "url",
        "repository_url",
    ):
        assert key in item, f"missing {key} (fidelity regression)"
    # A hit trades the issue's `closed_by` for real's flat `score` (see `_search_hit`).
    assert ("closed_by" in item, item.get("score")) == (False, 1.0)


def test_github_search_has_typed_response_schema(client):
    paths = client.get("/openapi.json").json()["paths"]
    searches = ("/github/search/issues", "/github/search/code")
    typed = {}
    for path in searches:
        schema = paths[path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        typed[path] = schema != {} and (
            "$ref" in schema or schema.get("type") in ("object", "array")
        )
    assert typed == dict.fromkeys(searches, True)


def test_github_operation_ids_unique(client):
    spec = client.get("/openapi.json").json()
    ids = [
        op["operationId"]
        for p, item in spec["paths"].items()
        if p.startswith("/github")
        for m, op in item.items()
        if isinstance(op, dict) and "operationId" in op
    ]
    assert len(ids) == len(set(ids))


# --- GitHub ---------------------------------------------------------------------


def test_github_issue_number_asserts_rather_than_re_hash_a_null_number():
    """`_issue_number` must not silently re-hash a NULL number back to a plain
    `synth.github_number`: a PROBED row (one whose served number came from a walk, not a pure hash)
    would then advertise a number nobody stored, unreachable at its own url. An assertion is
    strictly better: every non-file row gets a number at import (`resolve_github_numbers` raises
    rather than leave one NULL), so reaching here with one is a bug upstream, and failing loudly
    beats silently serving the wrong number."""
    from backlot.routers.github import _issue_number

    with pytest.raises(AssertionError, match="no number"):
        _issue_number({"number": None})


def test_github_issue_shape(tmp_path):
    from backlot.routers.github import _issue_obj, _pr_obj

    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "gh1",
                "repo": "gw",
                "title": "Bug",
                "content": "x",
                "author_email": "a@x.com",
                "state": "closed",
                "closed_at": "2026-02-01T00:00:00Z",
                "closed_by": "b@x.com",
                "assignees": ["a@x.com"],
                "milestone": "v2",
                "reactions": {"+1": 3, "heart": 1},
                "comments": [{"content": "c", "author_email": "b@x.com", "reactions": {"+1": 1}}],
            },
            {
                "source_type": "github",
                "doc_id": "pr1",
                "repo": "gw",
                "title": "PR",
                "content": "y",
                "author_email": "a@x.com",
                "subtype": "pull_request",
                "state": "closed",
                "merged_at": "2026-02-02T00:00:00Z",
                "merged_by": "b@x.com",
                "requested_reviewers": ["c@x.com"],
            },
        ],
    )
    conn = store.connect_ro(s.db_path)
    iss = _issue_obj(conn, "org", "gw", _gh_row(conn, "Bug"), "http://m/github")
    # The member counts, a pull's `state_reason` and the values no corpus states are the ones
    # `_issue_obj` records.
    shared = {"type": None, "issue_field_values": [], "performed_via_github_app": None}
    issue_only = {
        "sub_issues_summary": {"total": 0, "completed": 0, "percent_completed": 0},
        "issue_dependencies_summary": {
            "blocked_by": 0,
            "total_blocked_by": 0,
            "blocking": 0,
            "total_blocking": 0,
        },
        "pinned_comment": None,
        "status": None,
    }
    pull_view = _issue_obj(conn, "org", "gw", _gh_row(conn, "PR"), "http://m/github")
    assert (
        (len(iss), "draft" in iss),
        {key: iss.get(key, "absent") for key in {**shared, **issue_only}},
        (len(pull_view), pull_view["state"], pull_view["state_reason"], pull_view.get("draft")),
        {key: pull_view.get(key, "absent") for key in {**shared, **issue_only}},
    ) == (
        (35, False),
        {**shared, **issue_only},
        (33, "closed", None, False),
        {**shared, **dict.fromkeys(issue_only, "absent")},
    )
    # numeric id present and distinct from number (real connectors dedupe on id)
    assert iss["id"] != iss["number"] and isinstance(iss["id"], int)
    assert iss["node_id"]
    # `assignee` (singular) is 2022-11-28's; `2026-03-10` removed it in favour of `assignees[]`,
    # which every version has. The builders take the version so the two shapes come from one place.
    assert iss["assignee"]["login"] == "a" and iss["assignees"][0]["login"] == "a"
    assert iss["closed_at"].startswith("2026-02-01") and iss["closed_by"]["login"] == "b"
    assert iss["milestone"]["title"] == "v2"
    assert iss["state_reason"] == "completed" and iss["author_association"] == "MEMBER"
    # reactions is the full 8-key rollup with total_count
    assert iss["reactions"]["total_count"] == 4 and iss["reactions"]["+1"] == 3
    assert iss["reactions"]["eyes"] == 0

    row = _gh_row(conn, "Bug")
    newer = _issue_obj(conn, "org", "gw", row, "http://m/github", version="2026-03-10")
    assert "assignee" not in newer and newer["assignees"][0]["login"] == "a"
    assert set(iss) - set(newer) == {"assignee"}  # and nothing else moved with it

    pr_row = _gh_row(conn, "PR")
    pr = _pr_obj(conn, "org", "gw", pr_row, "http://m/github")
    assert pr["merged"] is True and pr["merged_by"]["login"] == "b"
    assert pr["requested_reviewers"][0]["login"] == "c"
    # a pull is not an issue with extra keys: the issue-only fields are absent at the builder, not
    # stripped by a route, so every caller of _pr_obj gets the same object
    assert ISSUE_ONLY_FIELDS.isdisjoint(pr), sorted(ISSUE_ONLY_FIELDS & set(pr))
    assert PULL_ONLY_FIELDS <= set(pr), sorted(PULL_ONLY_FIELDS - set(pr))
    pr_new = _pr_obj(conn, "org", "gw", pr_row, "http://m/github", version="2026-03-10")
    assert set(pr) - set(pr_new) == {"assignee", "merge_commit_sha"}


def test_github_comment_reactions(tmp_path):
    from backlot.routers.github import _gh_comment

    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "gh2",
                "repo": "gw",
                "title": "T",
                "content": "x",
                "comments": [
                    {"content": "hi", "author_email": "a@x.com", "reactions": {"heart": 2}}
                ],
            },
        ],
    )
    conn = store.connect_ro(s.db_path)
    # store.github_comments, not the shared doc_comments: only the github reader carries the
    # `id` the builder reports as the comment's `id`
    gh2 = _gh_row(conn, "T")
    c = store.github_comments(conn, gh2["repo"], gh2["number"])[0]
    obj = _gh_comment("org", "gw", 1, c, "http://m/github")
    assert obj["reactions"]["heart"] == 2 and obj["node_id"] and obj["url"]
    assert obj["reactions"]["total_count"] == 2
    assert obj["id"] == c["id"]


# --- sort, direction and the repository filters ---------------------------------------


def _assert_unparseable_refusal(response, anonymous, docs: str) -> None:
    """``response`` is real's spent-window 403 for an `Authorization` it reads as no credential:
    the anonymous caller's sentence in ``anonymous``, then the token's, a `status` and ``docs``."""
    body = response.json()
    rid = response.headers["x-github-request-id"]
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(rid.rsplit(":", 1)[1], 16)))
    assert body == {
        "message": f"{anonymous.json()['message']} If you reach out to GitHub Support for help, "
        f"please include the request ID {rid} and timestamp {stamp} UTC. For more on scraping "
        "GitHub and how it may affect your rights, please review our Terms of Service "
        "(https://docs.github.com/en/site-policy/github-terms/github-terms-of-service)",
        "documentation_url": docs,
        "status": "403",
    }


def _ratelimit(response) -> dict[str, str]:
    """The five `x-ratelimit-*` headers of a response, keyed without the prefix."""
    names = ("limit", "remaining", "used", "reset", "resource")
    return {n: response.headers[f"x-ratelimit-{n}"] for n in names}


def _numbers(c, path: str, h: dict, **params) -> list[int]:
    r = c.get(path, headers=h, params=params)
    assert r.status_code == 200, (path, params, r.text)
    return [x["number"] for x in r.json()]


def _sort_param(spec: dict, path: str, name: str) -> dict:
    params = spec["paths"][path]["get"]["parameters"]
    return next(p for p in params if p["name"] == name)


def test_github_sort_and_direction_order_the_issue_and_pull_listings_as_measured(tmp_path):
    """GitHub's OpenAPI description declares `sort` and `direction` on both listings with an enum
    and a default (issues `[created, updated, comments]` / `created` and `[asc, desc]` / `desc`;
    pulls `[created, updated, popularity, long-running]` / `created` and `[asc, desc]` with no
    default, read 2026-09-10); Backlot declared neither, read neither, and answered every request
    in the store's number order, so `?sort=updated` fetched the same rows as nothing at all.

    Each cell below is what api.github.com answered on 2026-09-09 and 2026-09-10 against
    `psf/requests` (the numbers are in `_ISSUE_ORDERING` and `_PULL_ORDERING`); the corpus here
    is six documents whose creation, update and comment orders all differ, so every cell tells the
    key it names from the others. The wire departs from the description in three places this
    corpus shows: a pull listing with `sort=created` sent is the REVERSE of one without (oldest
    first, where the prose says `desc`); `long-running` orders by creation and filters nothing
    (closed pulls from 2016 answered it); and `comments` and `popularity` order by a pull's
    conversation and review comments added together, a number no served member carries (5797's
    `comments: 105` sat between 211 and 122). A value outside either enum is absorbed and answers
    200 everywhere, in a different order per listing and per parameter, each measured.
    """
    when = {1: "01-10", 2: "02-10", 3: "03-10", 4: "04-10", 5: "05-10", 6: "06-10"}
    updated = {1: "06-20", 2: "02-11", 3: "03-11", 4: "07-01", 5: "05-11", 6: "06-12"}
    pulls = {2, 4, 6}
    ava = {"content": "c", "author_email": "ava@acme.com"}
    comments = {
        2: [ava, {**ava, "path": "src/a.py", "line": 1}, {**ava, "path": "src/b.py", "line": 2}],
        3: [ava, ava],
        5: [ava],
        6: [ava],
    }
    docs = [
        {
            "source_type": "github",
            "doc_id": f"gh-sorted-{n}",
            "repo": "sorted",
            "subtype": "pull_request" if n in pulls else "issue",
            "number": n,
            "title": f"Document {n}",
            "content": "body",
            "author_email": "bob@acme.com",
            "visibility": "public",
            "state": "open",
            "created": f"2026-{when[n]}T00:00:00Z",
            "updated": f"2026-{updated[n]}T00:00:00Z",
            "comments": comments.get(n, []),
            **({"head": f"feat/{n}", "base": "main"} if n in pulls else {}),
        }
        for n in range(1, 7)
    ]
    # The two paths document 2's review comments anchor to are files of this repo, so the comments
    # resolve and are served. `sort=comments` orders by the count the caller is served, and a
    # comment on a path no file answers is not one of them (see `store.github_comment_counts`).
    docs += [
        {
            "source_type": "github",
            "doc_id": f"gh-sorted-file-{path.replace('/', '-')}",
            "repo": "sorted",
            "subtype": "file",
            "path": path,
            "title": path,
            "content": "x = 1\n",
            "author_email": "bob@acme.com",
            "visibility": "public",
        }
        for path in ("src/a.py", "src/b.py")
    ]
    settings = build_corpus(tmp_path, docs, name="sorted.jsonl")
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        org = c.get("/_meta/users").json()["org"]
        spec = c.get("/openapi.json").json()
        issues_path = "/github/repos/{owner}/{repo}/issues"
        pulls_path = "/github/repos/{owner}/{repo}/pulls"
        sort = _sort_param(spec, issues_path, "sort")
        assert sort["description"] == "What to sort results by."
        assert sort["schema"]["enum"] == ["created", "updated", "comments"]
        assert sort["schema"]["default"] == "created" and sort["schema"]["type"] == "string"
        direction = _sort_param(spec, issues_path, "direction")
        assert direction["description"] == "The direction to sort the results by."
        assert direction["schema"]["enum"] == ["asc", "desc"]
        assert direction["schema"]["default"] == "desc"
        sort = _sort_param(spec, pulls_path, "sort")
        assert sort["description"].startswith("What to sort results by. `popularity` will sort by")
        assert sort["schema"]["enum"] == ["created", "updated", "popularity", "long-running"]
        assert sort["schema"]["default"] == "created"
        direction = _sort_param(spec, pulls_path, "direction")
        assert direction["description"] == (
            "The direction of the sort. Default: `desc` when sort is `created` or sort is not "
            "specified, otherwise `asc`."
        )
        assert direction["schema"]["enum"] == ["asc", "desc"]
        assert "default" not in direction["schema"]

        issues = f"/github/repos/{org}/sorted/issues"
        # the unsent order is `sort=created`'s, newest first, and every sort descends by default
        assert _numbers(c, issues, h) == [6, 5, 4, 3, 2, 1]
        assert _numbers(c, issues, h, sort="created") == [6, 5, 4, 3, 2, 1]
        assert _numbers(c, issues, h, sort="updated") == [4, 1, 6, 5, 3, 2]
        # 2 has one conversation comment and two review comments, and orders as three; a tie
        # keeps the unsent order whatever the direction (6 before 5 at one comment each, 4 before
        # 1 at none)
        assert _numbers(c, issues, h, sort="comments") == [2, 3, 6, 5, 4, 1]
        assert _numbers(c, issues, h, sort="comments", direction="asc") == [4, 1, 6, 5, 3, 2]
        (two,) = [x for x in c.get(issues, headers=h).json() if x["number"] == 2]
        assert two["comments"] == 1  # the served member counts the conversation alone
        assert _numbers(c, issues, h, direction="asc") == [1, 2, 3, 4, 5, 6]
        assert _numbers(c, issues, h, sort="updated", direction="asc") == [2, 3, 5, 6, 1, 4]
        # a value outside either enum drops the other parameter too, on this listing
        for absorbed in (
            {"sort": "bogus"},
            {"sort": "bogus", "direction": "asc"},
            {"direction": "bogus"},
            {"sort": "updated", "direction": "bogus"},
        ):
            assert _numbers(c, issues, h, **absorbed) == [6, 5, 4, 3, 2, 1], absorbed

        pulls = f"/github/repos/{org}/sorted/pulls"
        # newest first unsent, oldest first the moment a sort is sent, `created` included
        assert _numbers(c, pulls, h) == [6, 4, 2]
        assert _numbers(c, pulls, h, sort="created") == [2, 4, 6]
        assert _numbers(c, pulls, h, sort="updated") == [2, 6, 4]
        assert _numbers(c, pulls, h, sort="updated", direction="desc") == [4, 6, 2]
        assert _numbers(c, pulls, h, sort="popularity") == [4, 6, 2]
        assert _numbers(c, pulls, h, sort="popularity", direction="desc") == [2, 6, 4]
        assert _numbers(c, pulls, h, sort="long-running") == [2, 4, 6]  # no filter, see above
        assert _numbers(c, pulls, h, direction="asc") == [2, 4, 6]
        assert _numbers(c, pulls, h, direction="desc") == [6, 4, 2]
        # an unknown sort is read as `created` with the direction honoured; an unknown direction
        # is `desc` with the sort kept
        assert _numbers(c, pulls, h, sort="bogus") == [2, 4, 6]
        assert _numbers(c, pulls, h, sort="bogus", direction="desc") == [6, 4, 2]
        assert _numbers(c, pulls, h, direction="bogus") == [6, 4, 2]
        assert _numbers(c, pulls, h, sort="updated", direction="bogus") == [4, 6, 2]

        # the page urls carry the caller's own parameters and none the handler applied
        link = c.get(issues, headers=h, params={"sort": "updated", "per_page": 2}).headers["Link"]
        assert "sort=updated" in link and "direction=" not in link
        assert _numbers(c, issues, h, sort="updated", per_page=2, page=2) == [6, 5]
        link = c.get(pulls, headers=h, params={"per_page": 1}).headers["Link"]
        assert "sort=" not in link and "direction=" not in link
        assert _numbers(c, pulls, h, sort="created", per_page=1, page=2) == [4]


def test_github_issues_updated_in_the_same_second_stay_newest_first(tmp_path):
    """Under `sort=updated` the issue listing serves a tie newest first in either direction and the
    pull listing serves it by number in the direction asked (see `_ISSUE_ORDERING` and
    `_PULL_ORDERING`). Every document here shares one `updated_at`, so the whole answer is the tie.
    """
    updated = "2021-09-09T00:28:33Z"
    docs = [
        {
            "source_type": "github",
            "doc_id": f"tie-{n}",
            "repo": "ties",
            "subtype": "pull_request" if n > 3 else "issue",
            "number": n,
            "title": f"Document {n}",
            "content": "x",
            "author_email": "bob@acme.com",
            "visibility": "public",
            "state": "open",
            "created": f"2020-01-0{n}T00:00:00Z",
            "updated": updated,
            **({"head": f"feat/{n}", "base": "main"} if n > 3 else {}),
        }
        for n in range(1, 7)
    ]
    settings = build_corpus(tmp_path, docs, name="ties.jsonl")
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        org = c.get("/_meta/users").json()["org"]
        issues = f"/github/repos/{org}/ties/issues"
        # 6 is newest; the issue listing includes the pulls, and both directions keep that order
        assert _numbers(c, issues, h, sort="updated", direction="asc") == [6, 5, 4, 3, 2, 1]
        assert _numbers(c, issues, h, sort="updated", direction="desc") == [6, 5, 4, 3, 2, 1]
        pulls = f"/github/repos/{org}/ties/pulls"
        assert _numbers(c, pulls, h, sort="updated", direction="asc") == [4, 5, 6]
        assert _numbers(c, pulls, h, sort="updated") == [4, 5, 6]
        assert _numbers(c, pulls, h, sort="updated", direction="desc") == [6, 5, 4]


def test_github_type_visibility_sort_and_direction_on_the_repository_listings(tmp_path):
    """`GET /orgs/{org}/repos` takes `type`, `sort` and `direction` and `GET /user/repos`
    `visibility`, `sort` and `direction`, each declared in GitHub's OpenAPI description with an
    enum and a default (`type` `[all, public, private, forks, sources, member]` / `all`;
    `visibility` `[all, public, private]` / `all`; `sort` `[created, updated, pushed, full_name]`
    with `created` the default on the one and `full_name` on the other; `direction` with none),
    read 2026-09-10. Backlot declared none of the six and answered every request in name order.

    The orders are the cells `_ORG_REPO_ORDERING` and `_USER_REPO_ORDERING` carry, measured on
    api.github.com on 2026-09-09 and 2026-09-10 against the `psf` organization and the token's own
    repositories: an organization's repositories come OLDEST first with no sort and newest first
    with `sort=created` sent; `full_name` is the one sort that ascends by default; an unknown
    direction is `asc` on the organization listing and `desc` on the token's own, which makes the
    token's own the one listing here whose bare unknown direction is not its unsent order. `type`
    selects on the one fact a corpus states about a repository's kind, its ACL: `public` and
    `private` are the org-wide grant or its absence, `forks` and `member` answer nothing (every
    repository here is the organization's own and `fork: false`, as `type=member` answered `[]` for
    `psf`), `sources` and a value outside the enum answer every repository. `type` and
    `affiliation` on `/user/repos` select on what the caller is to each repository, which no corpus
    states, and stay undeclared. The three names are chosen so the derived creation order is not
    the name order, which the precondition below holds.
    """
    names = ("gateway", "ledger", "portal")
    by_created = sorted(names, key=lambda n: synth.epoch("repo:" + n))
    assert by_created != sorted(names), "pick names whose derived order differs from name order"
    docs = [
        {
            "source_type": "github",
            "doc_id": f"gh-{name}-issue",
            "repo": name,
            "title": f"{name} issue",
            "content": "body",
            "author_email": "bob@acme.com",
            "author_groups": ["engineering"],
            "group": "engineering",
            # `ledger` has no org-wide grant on any document, so it is the private repository
            "visibility": "group" if name == "ledger" else "public",
        }
        for name in names
    ]
    settings = build_corpus(tmp_path, docs, name="repos.jsonl")
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        org = c.get("/_meta/users").json()["org"]
        spec = c.get("/openapi.json").json()
        org_path, user_path = "/github/orgs/{org}/repos", "/github/user/repos"
        kind = _sort_param(spec, org_path, "type")
        assert kind["description"] == "Specifies the types of repositories you want returned."
        assert kind["schema"]["enum"] == ["all", "public", "private", "forks", "sources", "member"]
        assert kind["schema"]["default"] == "all"
        visibility = _sort_param(spec, user_path, "visibility")
        assert visibility["description"] == (
            "Limit results to repositories with the specified visibility."
        )
        assert visibility["schema"]["enum"] == ["all", "public", "private"]
        assert visibility["schema"]["default"] == "all"
        for path, default in ((org_path, "created"), (user_path, "full_name")):
            sort = _sort_param(spec, path, "sort")
            assert sort["description"] == "The property to sort the results by.", path
            assert sort["schema"]["enum"] == ["created", "updated", "pushed", "full_name"], path
            assert sort["schema"]["default"] == default, path
            direction = _sort_param(spec, path, "direction")
            assert direction["description"] == (
                "The order to sort by. Default: `asc` when using `full_name`, otherwise `desc`."
            ), path
            assert direction["schema"]["enum"] == ["asc", "desc"] and (
                "default" not in direction["schema"]
            ), path
        declared = {p["name"] for p in spec["paths"][user_path]["get"]["parameters"]}
        assert declared == {"visibility", "sort", "direction", "page", "per_page"}

        def listed(path, **params):
            r = c.get(path, headers=h, params=params)
            assert r.status_code == 200, (path, params, r.text)
            return [x["name"] for x in r.json()]

        by_name = sorted(names)
        newest_first = list(reversed(by_created))
        org_repos = f"/github/orgs/{org}/repos"
        assert listed(org_repos) == by_created
        assert listed(org_repos, sort="created") == newest_first
        assert listed(org_repos, sort="updated") == newest_first
        assert listed(org_repos, sort="pushed") == newest_first
        assert listed(org_repos, sort="full_name") == by_name
        assert listed(org_repos, sort="full_name", direction="desc") == by_name[::-1]
        assert listed(org_repos, direction="desc") == newest_first
        assert listed(org_repos, direction="asc") == by_created
        assert listed(org_repos, sort="bogus") == newest_first
        assert listed(org_repos, direction="bogus") == by_created
        assert listed(org_repos, sort="pushed", direction="bogus") == by_created
        assert listed(org_repos, sort="full_name", direction="bogus") == by_name
        assert listed(org_repos, type="private") == ["ledger"]
        assert listed(org_repos, type="public") == [n for n in by_created if n != "ledger"]
        assert listed(org_repos, type="forks") == [] and listed(org_repos, type="member") == []
        for every in ("all", "sources", "bogus"):
            assert listed(org_repos, type=every) == by_created, every
        (ledger,) = [x for x in c.get(org_repos, headers=h).json() if x["name"] == "ledger"]
        assert ledger["private"] is True and ledger["visibility"] == "private"

        user_repos = "/github/user/repos"
        assert listed(user_repos) == by_name
        assert listed(user_repos, sort="full_name") == by_name
        assert listed(user_repos, sort="created") == newest_first
        assert listed(user_repos, sort="created", direction="asc") == by_created
        assert listed(user_repos, direction="desc") == by_name[::-1]
        assert listed(user_repos, direction="asc") == by_name
        assert listed(user_repos, sort="bogus") == newest_first
        assert listed(user_repos, sort="created", direction="bogus") == newest_first
        # A bare unknown direction is `desc` here, the reverse of the unsent order, where the org
        # listing above answers its unsent order for the same request. Measured with no sort as
        # well as beside one, since the two listings part company on exactly this cell.
        assert listed(user_repos, direction="bogus") == by_name[::-1]
        assert listed(user_repos, visibility="private") == ["ledger"]
        assert listed(user_repos, visibility="public") == ["gateway", "portal"]
        assert listed(user_repos, visibility="bogus") == by_name
        # `type` is not declared on this listing and does not select either
        assert listed(user_repos, type="private") == by_name

        # the page urls carry the caller's own filters
        link = c.get(org_repos, headers=h, params={"type": "public", "per_page": 1}).headers["Link"]
        assert "type=public" in link and "sort=" not in link
        assert (
            listed(org_repos, type="public", per_page=1, page=2)
            == [n for n in by_created if n != "ledger"][1:]
        )
        link = c.get(user_repos, headers=h, params={"sort": "created", "per_page": 1}).headers[
            "Link"
        ]
        assert "sort=created" in link and "visibility=" not in link


# --- rate limits ------------------------------------------------------------------


def test_github_every_response_carries_the_five_ratelimit_headers_and_rate_limit_reports_them(
    tmp_path, monkeypatch
):
    """Real puts five `x-ratelimit-*` headers on every response its API gives and serves
    `GET /rate_limit`; Backlot sent none of the five on any response and answered the route 404,
    so a client that paces by `remaining` and sleeps until `reset` never ran that path here, and
    PyGithub's `get_rate_limit()` raised before a crawl's first request.

    Measured against api.github.com on 2026-09-09 and 2026-09-10 (curl unauthenticated, `gh api`
    authenticated): `limit: 60` on `core` and `10` on `search` for a caller with no credential,
    `5000`, `30` and `10` on `core`, `search` and `code_search` for a token; the five on the 200s,
    on the 404 for a repository that does not exist, on the 401s, on the blank-`q` 422 (against
    `search`) and on the version 400; a `HEAD` counted once (`remaining` 46 → 45); the 401 an
    anonymous code search gets counted against `core`, not `code_search`; `reset` in epoch
    seconds, the same on every answer inside a window; `GET /rate_limit` 200 with
    `resources.core`, `.search`, `.code_search` each `{limit, used, remaining, reset}` and `rate`
    beside them under `2022-11-28` and not under `2026-03-10`, carrying the five itself and not
    counting (two reads in a row both `used: 0`); a bad bearer on it the 401. The windows the route
    reports are the headers' (see the route's docstring). Past the limit, real refuses (403, `used`
    pinned at `limit`) — see `rate_limit_refusal` for that measurement, taken 2026-09-17.

    Five more answers measured 2026-09-21, each against the function that carries its measurement:
    `SEARCH_RATE_LIMIT_WINDOW`, `rate_limit_window`, `refused_a_credential`, `rate_limit_caller`
    and `honours_api_version`, with `_RESOURCE_ORDER` for the order the route lists them in.
    """
    from backlot.routers import github as gh

    settings = build_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "gh-rl-issue",
                "repo": "rl",
                "title": "Paced",
                "content": "body",
                "author_email": "bob@acme.com",
                "visibility": "public",
            },
            {
                "source_type": "github",
                "doc_id": "gh-rl-file",
                "repo": "rl",
                "subtype": "file",
                "path": "README.md",
                "title": "README.md",
                "content": "# rl\n",
                "author_email": "bob@acme.com",
                "visibility": "public",
            },
        ],
        name="rl.jsonl",
    )
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        users = c.get("/_meta/users").json()
        org, bob = users["org"], {"Authorization": f"Bearer {users['users'][0]['token']}"}
        repo = f"/github/repos/{org}/rl"

        first = c.get(repo, headers=h)
        assert first.status_code == 200
        five = _ratelimit(first)
        assert five == {
            "limit": "5000",
            "remaining": "4999",
            "used": "1",
            "reset": five["reset"],
            "resource": "core",
        }
        reset = int(five["reset"])
        # the HEAD counts once and carries the five with the rest of the GET's headers
        head = c.head(repo, headers=h)
        assert head.content == b"" and _ratelimit(head)["used"] == "2"
        # the errors count against `core` too: the 404, the version 400
        ghost = c.get(f"/github/repos/{org}/ghost-zz-9876", headers=h)
        assert (ghost.status_code, _ratelimit(ghost)["used"]) == (404, "3")
        bad_version = c.get(repo, headers={**h, "X-GitHub-Api-Version": "1999-01-01"})
        assert (bad_version.status_code, _ratelimit(bad_version)["used"]) == (400, "4")
        assert _ratelimit(bad_version)["reset"] == str(reset)  # the window stays put
        # search and code search are their own resources at their own limits
        found = c.get("/github/search/issues", headers=h, params={"q": f"repo:{org}/rl"})
        assert found.status_code == 200
        assert _ratelimit(found) == {
            "limit": "30",
            "remaining": "29",
            "used": "1",
            "reset": _ratelimit(found)["reset"],
            "resource": "search",
        }
        blank = c.get("/github/search/issues", headers=h, params={"q": ""})
        assert (blank.status_code, _ratelimit(blank)["used"]) == (422, "2")
        code = c.get("/github/search/code", headers=h, params={"q": "extension:md"})
        assert code.status_code == 200
        assert (_ratelimit(code)["limit"], _ratelimit(code)["resource"]) == ("10", "code_search")
        # a caller with no credential is counted by address at 60, the anonymous code search's
        # 401 against `core`, and the two search windows close a minute out where `core`'s closes
        # an hour out, within the second two windows opened a request apart can differ by when
        # each truncated its own `time.time()`
        search_gap = gh.SEARCH_RATE_LIMIT_WINDOW - gh.RATE_LIMIT_WINDOW
        assert abs(int(_ratelimit(found)["reset"]) - int(five["reset"]) - search_gap) <= 1
        assert abs(int(_ratelimit(code)["reset"]) - int(five["reset"]) - search_gap) <= 1
        anonymous = c.get("/github/user/repos")
        assert anonymous.status_code == 401
        assert _ratelimit(anonymous) == {
            "limit": "60",
            "remaining": "59",
            "used": "1",
            "reset": _ratelimit(anonymous)["reset"],
            "resource": "core",
        }
        anonymous_code = c.get("/github/search/code", params={"q": "extension:md"})
        assert anonymous_code.status_code == 401
        assert (_ratelimit(anonymous_code)["resource"], _ratelimit(anonymous_code)["used"]) == (
            "core",
            "2",
        )
        # another token is another window
        assert _ratelimit(c.get(repo, headers=bob))["used"] == "1"

        # the route reports the windows the headers report, and does not count
        status = c.get("/github/rate_limit", headers=h)
        assert status.status_code == 200
        assert status.headers["content-type"] == "application/json; charset=utf-8"
        core = {"limit": 5000, "used": 4, "remaining": 4996, "reset": reset}
        assert status.json() == {
            "resources": {
                "core": core,
                "search": {
                    "limit": 30,
                    "used": 2,
                    "remaining": 28,
                    "reset": int(_ratelimit(found)["reset"]),
                },
                "code_search": {
                    "limit": 10,
                    "used": 1,
                    "remaining": 9,
                    "reset": int(_ratelimit(code)["reset"]),
                },
            },
            "rate": core,
        }
        assert _ratelimit(status) == {**five, "remaining": "4996", "used": "4"}
        again = c.get("/github/rate_limit", headers=h)
        assert again.json() == status.json() and _ratelimit(again)["used"] == "4"
        # `resources` is the FIRST key on the wire under this version, which a dict comparison does
        # not see; real answers it before `rate`.
        assert list(status.json()) == ["resources", "rate"]
        # A trailing slash answers 404 with a valid token, carrying none of the five ratelimit
        # headers, the same as real answers any other path no route matches.
        trailing = c.get("/github/rate_limit/", headers=h, follow_redirects=False)
        assert trailing.status_code == 404
        assert not any(n.startswith("x-ratelimit-") for n in trailing.headers)
        assert (
            "rate"
            not in c.get(
                "/github/rate_limit", headers={**h, "X-GitHub-Api-Version": "2026-03-10"}
            ).json()
        )
        # no credential is answered at the anonymous limits; a bad one is the 401
        unauthenticated = c.get("/github/rate_limit")
        assert unauthenticated.status_code == 200
        resources = unauthenticated.json()["resources"]
        assert (resources["core"]["limit"], resources["core"]["used"]) == (60, 2)
        assert resources["search"]["limit"] == 10
        # that caller has no `code_search` window: it reads `core`'s, limit included
        assert resources["code_search"] == resources["core"]
        assert _ratelimit(unauthenticated)["limit"] == "60"
        # listed in real's order for a caller with no credential, which is not the token's order
        assert list(resources) == ["code_search", "core", "search"]
        assert list(status.json()["resources"]) == ["core", "search", "code_search"]
        # a credential with no token is one too, not the request with no header above, and so is a
        # tab after the scheme in a header that holds a comma, and more than one `Authorization`
        admin = h["Authorization"]
        admin_used = _ratelimit(c.get("/github/rate_limit", headers=h))["used"]
        for value in (
            "Bearer nope",
            "Bearer",
            "bearer nope",
            "TOKEN nope",
            "Bearer,",
            "Bearer ,nope",
            "token,nope",
            "Basic",
            "Basic,",
            "Basic !!!!",
            "Bearer \tnope",
            "Bearer\t,nope",
            "Bearer\tno,pe",
            "Basic\t!!,!!",
            (admin, admin),
            (admin, "Bearer nope"),
            ("", admin),
            ("Digest x", "Digest y"),
            ("Bearer\tnope", admin),
        ):
            values = value if isinstance(value, tuple) else (value,)
            refused = c.get("/github/rate_limit", headers=[("Authorization", v) for v in values])
            assert refused.status_code == 401
            assert refused.json() == {
                "message": "Bad credentials",
                "documentation_url": "https://docs.github.com/rest",
                "status": "401",
            }
            # a credential that did not resolve carries none of the five, no echo, and moves no
            # window — the address's, where it would have landed, stays put
            assert not any(n.startswith("x-ratelimit-") for n in refused.headers), value
            assert "x-github-api-version-selected" not in refused.headers, value
        # after a tab rather than a space, the same 401 carries the five of a window it has not
        # used, and still no echo
        for spelling in ("Bearer\tnope", "token\tnope", "Bearer\t nope"):
            tab = c.get("/github/rate_limit", headers={"Authorization": spelling})
            assert (tab.status_code, tab.json()) == (401, refused.json()), spelling
            assert "x-github-api-version-selected" not in tab.headers, spelling
            limits = _ratelimit(tab)
            assert [limits[k] for k in ("limit", "remaining", "used", "resource")] == [
                "60",
                "60",
                "0",
                "core",
            ], spelling
        assert c.get("/github/rate_limit").json()["resources"]["core"]["used"] == 2
        assert _ratelimit(c.get("/github/rate_limit", headers=h))["used"] == admin_used

        # a search endpoint's name carries `search` past the route it serves; an empty rest and a
        # name real serves no endpoint for read `core`
        assert _ratelimit(c.get("/github/search/issues/extra-zz"))["resource"] == "search"
        assert _ratelimit(c.get("/github/search/issues/"))["resource"] == "core"
        assert _ratelimit(c.get("/github/search/nonexistent-zz"))["resource"] == "core"

        # the route reads the version header from any request carrying an `Authorization`, one
        # real reads as no credential included, and from no other
        unparseable = {"Authorization": "Basic Zm9vOmJhcg=="}
        pinned = c.get(
            "/github/rate_limit", headers={**unparseable, "X-GitHub-Api-Version": "2026-03-10"}
        )
        assert "rate" not in pinned.json()
        assert pinned.headers["x-github-api-version-selected"] == "2026-03-10"
        assert (
            c.get(
                "/github/rate_limit", headers={**unparseable, "X-GitHub-Api-Version": "1999-01-01"}
            ).status_code
            == 400
        )
        for pin in ("2026-03-10", "1999-01-01"):
            anonymous_pin = c.get("/github/rate_limit", headers={"X-GitHub-Api-Version": pin})
            assert anonymous_pin.status_code == 200
            assert list(anonymous_pin.json()) == ["resources", "rate"]
            assert "x-github-api-version-selected" not in anonymous_pin.headers
        # the same unsupported version with no credential is the 400 on any other route
        assert c.get(repo, headers={"X-GitHub-Api-Version": "1999-01-01"}).status_code == 400

        # an `Authorization` real reads as no credential is counted apart from the address's bare
        # calls, in ONE window rather than one per value
        address = int(_ratelimit(c.get("/github/user/repos"))["used"])
        first = _ratelimit(c.get("/github/user/repos", headers=unparseable))
        second = _ratelimit(c.get("/github/user/repos", headers={"Authorization": "other-zz"}))
        assert (first["limit"], second["limit"]) == ("60", "60")
        assert int(second["used"]) == int(first["used"]) + 1
        assert int(first["used"]) < address  # its own window, not the address's
        # and so is a bearer after a tab, though it is refused as Bad credentials, and a `Basic`
        # value after a tab that does not decode
        tab = c.get("/github/user/repos", headers={"Authorization": "Bearer\tnope"})
        assert tab.json()["message"] == "Bad credentials"
        assert int(_ratelimit(tab)["used"]) == int(second["used"]) + 1
        basic_tab = c.get("/github/user/repos", headers={"Authorization": "Basic\t!!!!"})
        assert basic_tab.json()["message"] == "Requires authentication"
        assert int(_ratelimit(basic_tab)["used"]) == int(_ratelimit(tab)["used"]) + 1
        # and so is a `Basic` value naming forty lower-case hex digits, or `GHP_` and 36 letters,
        # though it is refused as Bad credentials (see `backlot.auth.github_credential`)
        used = int(_ratelimit(basic_tab)["used"])
        for value in ("x:" + "a" * 40, "x:GHP_" + "A" * 36):
            shaped = c.get(
                "/github/user/repos",
                headers={"Authorization": "Basic " + base64.b64encode(value.encode()).decode()},
            )
            assert shaped.json()["message"] == "Bad credentials"
            assert _ratelimit(shaped)["limit"] == "60"
            assert int(_ratelimit(shaped)["used"]) == used + 1
            used += 1
        assert int(_ratelimit(c.get("/github/user/repos"))["used"]) == address + 1

        # A token's webhook operations share a 500/minute window, reads and writes and their
        # 404s alike; anonymous 401s stay on core (see `rate_limit_resource` for the measurement).
        windows = c.app.state.github_rate_limits
        webhook_start = int(windows.clock())
        windows.clock = lambda: webhook_start
        hook_paths = [
            f"{repo}/hooks",
            f"{repo}/hooks/1",
            f"{repo}/hooks/x",
            f"{repo}/hooks/1/config",
            f"{repo}/hooks/1/deliveries",
            f"{repo}/hooks/1/deliveries/1",
            f"/github/orgs/{org}/hooks",
            f"/github/orgs/{org}/hooks/1/deliveries",
            f"{repo}/HOOKS",
        ]
        answers = []
        expected = []
        for used, path in enumerate(hook_paths, 1):
            response = c.get(path, headers=h)
            answers.append((response.status_code, _ratelimit(response)))
            expected.append(
                (
                    404,
                    {
                        "resource": "webhook_deliveries",
                        "limit": "500",
                        "used": str(used),
                        "remaining": str(500 - used),
                        "reset": str(webhook_start + 60),
                    },
                )
            )
        assert answers == expected
        assert _ratelimit(c.get("/github/rate_limit", headers=h))["used"] == admin_used
        assert _ratelimit(c.head(hook_paths[0], headers=h))["used"] == str(len(hook_paths) + 1)
        writes = [
            ("POST", f"{repo}/hooks"),
            ("PATCH", f"{repo}/hooks/1"),
            ("DELETE", f"{repo}/hooks/1"),
            ("PATCH", f"{repo}/hooks/1/config"),
            ("POST", f"{repo}/hooks/1/pings"),
            ("POST", f"{repo}/hooks/1/tests"),
            ("POST", f"{repo}/hooks/1/deliveries/1/attempts"),
            ("POST", f"/github/orgs/{org}/hooks"),
            ("PATCH", f"/github/orgs/{org}/hooks/1/config"),
            ("POST", f"/github/orgs/{org}/hooks/1/pings"),
            ("POST", f"{repo}/HOOKS"),
        ]
        written = [c.request(method, path, headers=h, json={}) for method, path in writes]
        assert [
            (r.status_code, _ratelimit(r)["resource"], _ratelimit(r)["used"]) for r in written
        ] == [(404, "webhook_deliveries", str(used)) for used in range(11, 22)]
        assert _ratelimit(c.get("/github/rate_limit", headers=h))["used"] == admin_used
        unsupported = [
            ("GET", f"{repo}/hooks/1/pings"),
            ("GET", f"{repo}/hooks/1/tests"),
            ("GET", f"{repo}/hooks/1/deliveries/1/attempts"),
            ("PUT", f"{repo}/hooks/1"),
            ("POST", f"/github/orgs/{org}/hooks/1/tests"),
        ]
        unmatched = [c.request(method, path, headers=h) for method, path in unsupported]
        assert [(r.status_code, "x-ratelimit-limit" in r.headers) for r in unmatched] == [
            (404, False)
        ] * len(unsupported)
        for path in (hook_paths[0], hook_paths[0] + "/1/pings"):
            anonymous_write = c.post(path, json={})
            assert (
                anonymous_write.status_code,
                _ratelimit(anonymous_write)["resource"],
                _ratelimit(anonymous_write)["limit"],
            ) == (401, "core", "60")
        assert _ratelimit(c.get(hook_paths[0], headers=bob))["used"] == "1"
        anonymous_hook = c.get(hook_paths[0])
        assert (
            anonymous_hook.status_code,
            _ratelimit(anonymous_hook)["resource"],
            _ratelimit(anonymous_hook)["limit"],
        ) == (401, "core", "60")
        bad_hook = c.get(hook_paths[0], headers={"Authorization": "Bearer nope"})
        assert bad_hook.status_code == 401
        assert not any(name.startswith("x-ratelimit-") for name in bad_hook.headers)
        invalid_version = c.get(hook_paths[0], headers={**h, "X-GitHub-Api-Version": "1999-01-01"})
        assert (invalid_version.status_code, _ratelimit(invalid_version)["resource"]) == (
            400,
            "webhook_deliveries",
        )
        assert "x-github-api-version-selected" not in invalid_version.headers
        for path in (hook_paths[1] + "/nope", hook_paths[1] + "/"):
            unknown_hook = c.get(path, headers=h)
            assert unknown_hook.status_code == 404
            assert not any(name.startswith("x-ratelimit-") for name in unknown_hook.headers)

        # a minute on, the two search windows are new ones where `core`'s is the one it was
        windows = c.app.state.github_rate_limits
        opened = windows.clock()
        windows.clock = lambda: opened + gh.SEARCH_RATE_LIMIT_WINDOW + 1
        issues = c.get("/github/search/issues", headers=h, params={"q": f"repo:{org}/rl"})
        assert _ratelimit(issues)["used"] == "1"
        assert _ratelimit(c.get(repo, headers=h))["used"] == "5"

        # an hour on, the window is a new one: `used` starts over and `reset` moves by the hour
        windows = c.app.state.github_rate_limits
        now = windows.clock()
        windows.clock = lambda: now + gh.RATE_LIMIT_WINDOW + 1
        rolled = _ratelimit(c.get(repo, headers=h))
        assert (rolled["used"], rolled["remaining"]) == ("1", "4999")
        assert int(rolled["reset"]) == int(now) + gh.RATE_LIMIT_WINDOW + 1 + gh.RATE_LIMIT_WINDOW
        # past the limit the window refuses: 403, the five headers with `used` pinned at `limit`,
        # and the request itself is not counted (`used` stays put across repeats)
        monkeypatch.setitem(gh.RATE_LIMITS, "core", gh._ResourceLimit(60, 2, gh.RATE_LIMIT_WINDOW))
        spent = _ratelimit(c.get(repo, headers=h))
        assert spent == {**rolled, "limit": "2", "remaining": "0", "used": "2"}
        over = c.get(repo, headers=h)
        assert over.status_code == 403
        # The envelope's shape and `documentation_url` are real's for a TOKEN — three members,
        # `status` included, and its own anchor; `message` quotes the answer's own request id and
        # that id's second (see `_rate_limit_exceeded_message`).
        admin_id = synth.github_user_id("admin")
        rid = over.headers["x-github-request-id"]
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(rid.rsplit(":", 1)[1], 16)))
        assert over.json() == {
            "message": (
                f"API rate limit exceeded for user ID {admin_id}. If you reach out to GitHub "
                f"Support for help, please include the request ID {rid} and timestamp {stamp} UTC. "
                "For more on scraping GitHub and how it may affect your rights, please review our "
                "Terms of Service (https://docs.github.com/en/site-policy/github-terms/"
                "github-terms-of-service)"
            ),
            "documentation_url": (
                "https://docs.github.com/en/rest/using-the-rest-api/"
                "getting-started-with-the-rest-api#rate-limiting"
            ),
            "status": "403",
        }
        assert _ratelimit(over) == spent  # pinned, not counted
        again = c.get(repo, headers=h)
        assert again.status_code == 403
        assert _ratelimit(again) == spent  # still pinned on a second refusal
        # `/rate_limit` keeps answering through the same exhaustion — the one route a client reads
        # its way out of a spent window with
        assert c.get("/github/rate_limit", headers=h).status_code == 200

        # the refusal is per-resource, not always `core`: driving `code_search` to its own
        # (separately monkeypatched) cap refuses with `x-ratelimit-resource: code_search`
        monkeypatch.setitem(
            gh.RATE_LIMITS, "code_search", gh._ResourceLimit(10, 1, gh.SEARCH_RATE_LIMIT_WINDOW)
        )
        first_code = c.get("/github/search/code", headers=h, params={"q": "extension:md"})
        assert first_code.status_code == 200
        code_refused = c.get("/github/search/code", headers=h, params={"q": "extension:md"})
        assert code_refused.status_code == 403
        assert _ratelimit(code_refused)["resource"] == "code_search"

        # The webhook bucket exhausts and rolls over independently of the spent core window.
        monkeypatch.setitem(
            gh.RATE_LIMITS,
            "webhook_deliveries",
            gh._ResourceLimit(60, 1, gh.WEBHOOK_RATE_LIMIT_WINDOW),
        )
        first_hook = c.get(hook_paths[0], headers=h)
        refused_hook = c.get(hook_paths[0], headers=h)
        refused_write = c.post(hook_paths[0], headers=h, json={})
        assert (first_hook.status_code, refused_hook.status_code, refused_write.status_code) == (
            404,
            403,
            403,
        )
        assert _ratelimit(refused_write) == _ratelimit(first_hook)
        assert _ratelimit(refused_hook) == _ratelimit(first_hook)
        assert _ratelimit(refused_hook)["resource"] == "webhook_deliveries"
        assert _ratelimit(refused_hook)["used"] == "1"
        webhook_now = windows.clock()
        windows.clock = lambda: webhook_now + 61
        fresh_hook = c.get(hook_paths[0], headers=h)
        assert (fresh_hook.status_code, _ratelimit(fresh_hook)["used"]) == (404, "1")
        assert int(_ratelimit(fresh_hook)["reset"]) == int(webhook_now) + 121
        assert c.get(repo, headers=h).status_code == 403


@pytest.mark.parametrize(
    "authorization, counted, resource, used, after",
    [
        ("Bearer {admin}", "search/issues?q=x", "search", 1, (1, 57)),
        ("Digest x", "search/issues?q=x", "search", 1, (1, 57)),
        (None, "repos/{org}/codebase", "core", 1, (1, 3597)),
        ("Basic eDp5", "search/code?q=x", "code_search", 0, (0, 57)),
        (None, "search/issues?q=x", "search", 1, (0, 60)),
    ],
)
def test_github_a_rate_limit_read_opens_no_window(
    gh_client, gh_org, gh_user_tokens, authorization, counted, resource, used, after
):
    """Two reads before anything is counted each answer a full window from themselves, the request
    after them, counted or refused, opens the window the next read counts down to, but for a search
    with no `Authorization`, which that read does not report, and a read once that window's time is
    up opens no new one. ``after`` is the `used` and the seconds to `reset` of the read three
    seconds after the request (`RateLimitWindows.status`, `RateLimitWindows.opened` and
    `RateLimitWindows.unused` have the measurements)."""
    from backlot.routers import github as gh

    c, _ = gh_client
    t = [2_000_000_000]
    c.app.state.github_rate_limits = gh.RateLimitWindows(clock=lambda: t[0])
    h = {}
    if authorization is not None:
        h["Authorization"] = authorization.format(admin=gh_user_tokens["admin"])
    length = gh.RATE_LIMITS[resource].window

    def read():
        window = c.get("/github/rate_limit", headers=h).json()["resources"][resource]
        return window["used"], window["reset"] - t[0]

    assert read() == (0, length)
    t[0] += 3
    assert read() == (0, length)
    t[0] += 3
    five = _ratelimit(c.get(f"/github/{counted.format(org=gh_org)}", headers=h))
    assert (five["used"], int(five["reset"]) - t[0]) == (str(used), length)
    t[0] += 3
    assert read() == after
    t[0] += length
    assert read() == (0, length)
    t[0] += 3
    assert read() == (0, length)


@pytest.mark.parametrize(
    "method, path",
    [
        ("DELETE", "installation/token"),
        ("PATCH", "repos/{org}/codebase"),
        ("PUT", "user/following/octocat"),
    ],
)
def test_github_an_answer_that_counts_nothing_opens_no_window(gh_client, gh_org, method, path):
    """The read after each still answers `core` a full window from itself (see
    `RateLimitWindows.status`)."""
    from backlot.routers import github as gh

    c, _ = gh_client
    t = [2_000_000_000]
    c.app.state.github_rate_limits = gh.RateLimitWindows(clock=lambda: t[0])
    h = {"Authorization": "Digest x"}
    assert c.request(method, f"/github/{path.format(org=gh_org)}", headers=h).status_code == 401
    t[0] += 3
    core = c.get("/github/rate_limit", headers=h).json()["resources"]["core"]
    assert (core["used"], core["reset"] - t[0]) == (0, gh.RATE_LIMIT_WINDOW)


def test_github_rate_limit_refuses_an_anonymous_caller_too_and_the_switch_turns_it_off(
    tmp_path, monkeypatch
):
    """Refusal is not token-only: a caller with no credential is refused the same as a token once
    its own window is spent, with the message real gives that caller
    (`_rate_limit_exceeded_message`).

    The anonymous caller's 403 outranks a trailing slash's 404, where a token's spent window leaves
    it the 404.

    `Settings.github_enforce_rate_limits` is the escape hatch instead of a non-refusing default:
    off, nothing is refused, but the reported `used` still never climbs past `limit`."""
    from backlot.routers import github as gh

    with corpus_client(tmp_path, []) as (c, settings):
        monkeypatch.setitem(
            gh.RATE_LIMITS, "core", gh._ResourceLimit(2, 5000, gh.RATE_LIMIT_WINDOW)
        )
        first = c.get("/github/user/repos")
        second = c.get("/github/user/repos")
        assert (first.status_code, second.status_code) == (401, 401)
        assert _ratelimit(second) == {
            "limit": "2",
            "remaining": "0",
            "used": "2",
            "reset": _ratelimit(second)["reset"],
            "resource": "core",
        }
        refused = c.get("/github/user/repos")
        assert refused.status_code == 403
        # `github.media_type_header` leaves a spent window's 403 out, and its docstring says why
        assert "x-github-media-type" not in refused.headers
        assert refused.json() == {
            "message": (
                "API rate limit exceeded for testclient. (But here's the good news: "
                "Authenticated requests get a higher rate limit. Check out the documentation "
                "for more details.)"
            ),
            "documentation_url": (
                "https://docs.github.com/rest/overview/resources-in-the-rest-api#rate-limiting"
            ),
        }
        assert _ratelimit(refused) == _ratelimit(second)  # pinned, not counted

        # the refusal outranks the version check too, once the window is actually spent (measured
        # against api.github.com 2026-09-22, anonymous, driven to the window's own cap): a bad
        # `X-GitHub-Api-Version` on the same spent resource still answers 403, not the version's
        # 400, where the identical header on a resource with room left — `search`, untouched here
        # — gets the version's 400 as its control.
        bad_version_spent = c.get(
            "/github/user/repos", headers={"X-GitHub-Api-Version": "1999-01-01"}
        )
        assert bad_version_spent.status_code == 403
        assert "x-github-media-type" not in bad_version_spent.headers
        assert _ratelimit(bad_version_spent) == _ratelimit(second)  # still pinned, not counted
        control = c.get(
            "/github/search/issues",
            params={"q": "x"},
            headers={"X-GitHub-Api-Version": "1999-01-01"},
        )
        assert control.status_code == 400

        # the refusal outranks `refuse_a_trailing_slash_on_github`'s own 404 for a trailing slash
        # on an existing route too — that middleware runs OUTSIDE this one, so a path it intercepts
        # would otherwise never reach the refusal at all (measured against api.github.com
        # 2026-09-23, anonymous, the same spent window): `/user/repos/`, real's own 404 case per
        # that middleware's docstring, answers this 403 instead once the window is spent.
        trailing_slash = c.get("/github/user/repos/", follow_redirects=False)
        assert trailing_slash.status_code == 403
        assert _ratelimit(trailing_slash) == _ratelimit(second)  # pinned, not counted

        # a token's spent window leaves a trailing slash its 404
        # (`refuse_a_trailing_slash_on_github`)
        monkeypatch.setitem(gh.RATE_LIMITS, "core", gh._ResourceLimit(2, 1, gh.RATE_LIMIT_WINDOW))
        token = {"Authorization": f"Bearer {settings.admin_token}"}
        c.get("/github/user/repos", headers=token)
        assert c.get("/github/user/repos", headers=token).status_code == 403
        assert c.get("/github/search/issues/", headers=token).status_code == 404

        # `RATE_LIMIT_PATH` stays the one escape hatch — real keeps answering it through
        # exhaustion — and its trailing-slash spelling is not refused either: the front that
        # answers `/rate_limit` answers it, a plain-text 404 with none of the five
        assert c.get("/github/rate_limit").status_code == 200
        for slashed in ("/github/rate_limit/", "/github/rate_limit//"):
            rate_limit_slash = c.get(slashed, follow_redirects=False)
            assert rate_limit_slash.status_code == 404, slashed
            assert rate_limit_slash.headers["content-type"] == "text/plain; charset=utf-8"
            assert rate_limit_slash.text == "404 Not Found"
            assert not any(n.startswith("x-ratelimit-") for n in rate_limit_slash.headers)

        # a bearer after a tab is counted in the unparseable window instead, so it is that window's
        # refusal once two `Digest x` have spent it (see `refused_without_a_window`)
        for _ in range(2):
            digest = c.get("/github/user/repos", headers={"Authorization": "Digest x"})
            assert digest.status_code == 401
        tab_spent = c.get("/github/user/repos", headers={"Authorization": "Bearer\tnope"})
        assert tab_spent.status_code == 403
        _assert_unparseable_refusal(tab_spent, refused, gh.TOKEN_RATE_LIMIT_EXCEEDED_DOCS)
        # a `Basic` value of the two counted shapes is counted in that window too, but stays its own
        # 401 once it is spent where a space follows `Basic`, and is the refusal after a tab
        for value in (b"x:" + b"a" * 40, b"x:GHP_" + b"A" * 36):
            encoded = base64.b64encode(value).decode()
            shaped = c.get("/github/user/repos", headers={"Authorization": "Basic " + encoded})
            assert (shaped.status_code, shaped.json()["message"]) == (401, "Bad credentials")
            assert _ratelimit(shaped) == _ratelimit(tab_spent)
            tabbed = c.get("/github/user/repos", headers={"Authorization": "Basic\t" + encoded})
            assert tabbed.status_code == 403
            _assert_unparseable_refusal(tabbed, refused, gh.TOKEN_RATE_LIMIT_EXCEEDED_DOCS)
        # the token after `Basic` and a space is that token, refused with the token's page
        as_basic = base64.b64encode(f"x:{settings.admin_token}".encode()).decode()
        basic_token = c.get("/github/user/repos", headers={"Authorization": "Basic " + as_basic})
        assert (basic_token.status_code, basic_token.json()["documentation_url"]) == (
            403,
            gh.TOKEN_RATE_LIMIT_EXCEEDED_DOCS,
        )
        # after a tab, code search reads it as no credential and answers its 401 ahead of the
        # token's spent `code_search` window, where after a space it is that window's 403
        monkeypatch.setitem(
            gh.RATE_LIMITS, "code_search", gh._ResourceLimit(10, 1, gh.SEARCH_RATE_LIMIT_WINDOW)
        )
        searched = [
            c.get("/github/search/code", params={"q": "x"}, headers={"Authorization": value})
            for value in (token["Authorization"],) * 2 + ("Bearer\t" + settings.admin_token,)
        ]
        assert [r.status_code for r in searched] == [200, 403, 401]
        assert not any(n.startswith("x-ratelimit-") for n in searched[2].headers)

        # `Bearer nope` is its own 401 on both spent windows, not the refusal
        bad_bearer = c.get("/github/user/repos", headers={"Authorization": "Bearer nope"})
        assert bad_bearer.status_code == 401
        assert not any(n.startswith("x-ratelimit-") for n in bad_bearer.headers)

        # a header real reads as no credential, on a path off real's routes, gets that path's
        # ordinary 404 rather than this refusal (see `_github_routes`)
        basic_unmatched = c.get(
            "/github/nonexistent-zz", headers={"Authorization": "Basic Zm9vOmJhcg=="}
        )
        assert basic_unmatched.status_code == 404
        assert not any(n.startswith("x-ratelimit-") for n in basic_unmatched.headers)

        # the refusal is per-resource, not always `core`: driving `search` to its own (separately
        # monkeypatched, already-spent-by-`control`-above) cap refuses with
        # `x-ratelimit-resource: search`
        monkeypatch.setitem(
            gh.RATE_LIMITS, "search", gh._ResourceLimit(1, 30, gh.SEARCH_RATE_LIMIT_WINDOW)
        )
        search_refused = c.get("/github/search/issues", params={"q": "x"})
        assert search_refused.status_code == 403
        assert _ratelimit(search_refused)["resource"] == "search"

        # the switch: no refusal, and `used` still capped in what is reported
        monkeypatch.setattr(gh.get_settings(), "github_enforce_rate_limits", False)
        let_through = c.get("/github/user/repos")
        assert let_through.status_code == 401
        assert _ratelimit(let_through) == {**_ratelimit(second), "used": "2"}


def test_github_a_trailing_slash_is_404_not_a_redirect(gh_client, gh_admin_h, gh_org):
    """Drives the paths `refuse_a_trailing_slash_on_github` documents the measurement for, the
    id-keyed spellings of four of them among them: each 404 with a valid token, carrying neither the
    five `x-ratelimit-*` headers nor the API-version echo; a valid token's window does not move
    across two of them; a bad bearer answers the same 404 rather than its own 401, and is counted
    nowhere either; two anonymous requests in a row carry the five and count, except on
    `/rate_limit/`, whose anonymous 404 is plain text and carries none. A route that ends in a path
    parameter answers its own trailing slash instead, so `/contents/` keeps the root listing's 200.
    See that middleware's docstring for the measurement.
    """
    c, _ = gh_client
    repo_id = synth.github_user_id("codebase")
    org_id = synth.github_user_id(gh_org)
    for path in (
        f"/github/repos/{gh_org}/codebase/",
        f"/github/repos/{gh_org}/codebase/pulls/",
        f"/github/orgs/{gh_org}/",
        f"/github/orgs/{gh_org}/repos/",
        "/github/user/repos/",
        "/github/rate_limit/",
        # the id-keyed spelling `_page_base_url` emits, which `resolve_github_id_paths` rewrites
        # to the four entries above it, the slash still on them
        f"/github/repositories/{repo_id}/",
        f"/github/repositories/{repo_id}/pulls/",
        f"/github/organizations/{org_id}/",
        f"/github/organizations/{org_id}/repos/",
    ):
        r = c.get(path, headers=gh_admin_h, follow_redirects=False)
        assert r.status_code == 404, path
        assert "location" not in r.headers
        assert r.json() == {
            "message": "Not Found",
            "documentation_url": "https://docs.github.com/rest",
            "status": "404",
        }
        assert r.headers["content-type"] == "application/json; charset=utf-8"
        assert not any(n.startswith("x-ratelimit-") for n in r.headers)
        assert "x-github-api-version-selected" not in r.headers

    # the slash-free paths still answer 200, id-keyed ones included
    assert c.get(f"/github/repos/{gh_org}/codebase", headers=gh_admin_h).status_code == 200
    assert c.get("/github/user/repos", headers=gh_admin_h).status_code == 200
    assert c.get(f"/github/repositories/{repo_id}", headers=gh_admin_h).status_code == 200
    assert c.get(f"/github/organizations/{org_id}", headers=gh_admin_h).status_code == 200

    # `/contents/{path:path}` matches the empty path, so the slash reaches the route rather than
    # the refusal above, and answers the root listing `/contents` answers (real: 200 for both).
    root = c.get(f"/github/repos/{gh_org}/codebase/contents", headers=gh_admin_h)
    slashed = c.get(
        f"/github/repos/{gh_org}/codebase/contents/", headers=gh_admin_h, follow_redirects=False
    )
    assert slashed.status_code == 200
    assert slashed.json() == root.json()

    # an unsupported API version is the slash's 404 rather than the 400 the slash-free spelling
    # answers: the route dependency that refuses the version is never reached
    stale = {**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"}
    assert c.get(f"/github/repos/{gh_org}/codebase", headers=stale).status_code == 400
    assert c.get(f"/github/repos/{gh_org}/codebase/", headers=stale).status_code == 404

    # a valid token's window does not move across a refusal, by either spelling
    before = _ratelimit(c.get(f"/github/repos/{gh_org}/codebase", headers=gh_admin_h))
    c.get(f"/github/repos/{gh_org}/codebase/", headers=gh_admin_h)
    c.get(f"/github/repositories/{repo_id}/", headers=gh_admin_h)
    after = _ratelimit(c.get(f"/github/repos/{gh_org}/codebase", headers=gh_admin_h))
    assert int(after["used"]) == int(before["used"]) + 1

    # anonymous, the slash's 404 carries the five and counts
    path = f"/github/repos/{gh_org}/codebase/"
    first = _ratelimit(c.get(path))
    assert first["resource"] == "core"
    second = _ratelimit(c.get(path))
    assert int(second["used"]) == int(first["used"]) + 1
    assert int(second["remaining"]) == int(first["remaining"]) - 1

    # the slash wins over a bad bearer: still the 404, not the credential's own 401 — and real
    # gives that one none of the five and counts it against no window, the anonymous one included
    bad = c.get(
        path,
        headers={"Authorization": "Bearer usr-not-a-real-token"},
        follow_redirects=False,
    )
    assert bad.status_code == 404
    assert bad.json() == {
        "message": "Not Found",
        "documentation_url": "https://docs.github.com/rest",
        "status": "404",
    }
    assert not any(n.startswith("x-ratelimit-") for n in bad.headers)
    assert int(_ratelimit(c.get(path))["used"]) == int(second["used"]) + 1
    unparseable = c.get(path, headers={"Authorization": "Basic Zm9vOmJhcg=="})
    assert unparseable.status_code == 404
    assert not any(n.startswith("x-ratelimit-") for n in unparseable.headers)

    # except `/rate_limit/`: anonymous, it is a plain-text 404 that carries none and counts nowhere
    before = _ratelimit(c.get("/github/rate_limit"))
    for _ in range(2):
        rate_limit_slash = c.get("/github/rate_limit/", follow_redirects=False)
        assert (rate_limit_slash.status_code, rate_limit_slash.text) == (404, "404 Not Found")
        assert rate_limit_slash.headers["content-type"] == "text/plain; charset=utf-8"
        assert not any(n.startswith("x-ratelimit-") for n in rate_limit_slash.headers)
    assert _ratelimit(c.get("/github/rate_limit"))["used"] == before["used"]

    # a path real does not route answers like the trailing-slash spelling of one (see
    # `_github_routes`)
    unmatched = c.get("/github/nonexistent-route-zz", headers=gh_admin_h)
    assert unmatched.status_code == 404
    assert not any(n.startswith("x-ratelimit-") for n in unmatched.headers)
    assert "x-github-api-version-selected" not in unmatched.headers
    matched = c.get(f"/github/repos/{gh_org}/ghost-zz-9876", headers=gh_admin_h)
    assert matched.status_code == 404
    assert any(n.startswith("x-ratelimit-") for n in matched.headers)
    assert "x-github-api-version-selected" in matched.headers
    anon_unmatched = c.get("/github/nonexistent-route-zz")
    assert anon_unmatched.status_code == 404
    assert "x-github-api-version-selected" not in anon_unmatched.headers
    anon_again = _ratelimit(c.get("/github/nonexistent-route-zz"))
    assert int(anon_again["used"]) == int(_ratelimit(anon_unmatched)["used"]) + 1
    # see `_github_routes` for the measurement of a header real reads as no credential
    basic = c.get("/github/nonexistent-route-zz", headers={"Authorization": "Basic Zm9vOmJhcg=="})
    assert basic.status_code == 404
    assert not any(n.startswith("x-ratelimit-") for n in basic.headers)
    assert any(
        n.startswith("x-ratelimit-")
        for n in c.get(
            f"/github/repos/{gh_org}/ghost-zz-9876",
            headers={"Authorization": "Basic Zm9vOmJhcg=="},
        ).headers
    )


#: Rows for ``backlot.main._a_github_route_spelt_in_another_case``: a method, a `/github` path, who
#: sends it, and the status, `x-ratelimit-resource` and `x-github-api-version-selected` it gets,
#: the body being the one `/nope` gets from the same sender — or, on a row real refuses a
#: credential on, the one the spelling as published gets from the same sender.
_SPELT_IN_ANOTHER_CASE_ROWS = [
    ("GET", "/RATE_LIMIT", "admin", 404, "core", "2022-11-28"),
    ("GET", "/Rate_Limit", "admin", 404, "core", "2022-11-28"),
    ("GET", "/ZEN", "admin", 404, "core", "2022-11-28"),
    ("GET", "/REPOS/{org}/codebase", "admin", 404, "core", "2022-11-28"),
    ("GET", "/RATE_LIMIT", "no credential", 404, "core", "2022-11-28"),
    ("HEAD", "/RATE_LIMIT", "no credential", 404, "core", "2022-11-28"),
    ("POST", "/RATE_LIMIT", "admin", 404, None, None),
    ("GET", "/RATE_LIMIT/", "admin", 404, None, None),
    ("PATCH", "/REPOS/{org}/zz-probe-9876", "admin", 404, "core", "2022-11-28"),
    ("GET", "/ZEN", "bad bearer", 401, None, None),
    ("GET", "/RATE_LIMIT", "bad bearer", 401, None, None),
    ("GET", "/USER/keys", "bad bearer", 401, None, None),
    ("GET", "/User/Repos", "bad bearer", 401, None, None),
    ("GET", "/User/Repos", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/USER/repos", "no credential", 404, "core", "2022-11-28"),
    ("HEAD", "/USER/repos", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/USER/keys", "no credential", 401, "core", None),
    ("HEAD", "/USER/keys", "no credential", 401, "core", None),
    ("GET", "/User/Keys", "no credential", 401, "core", None),
    ("GET", "/NOTIFICATIONS", "no credential", 401, "core", None),
    ("GET", "/repos/{org}/codebase/HOOKS", "no credential", 401, "core", None),
    ("GET", "/REPOS/{org}/codebase/hooks", "no credential", 401, "core", None),
    ("GET", "/REPOS/{org}/codebase/HOOKS", "no credential", 401, "core", None),
    ("GET", "/REPOS/{org}/codebase%00/hooks", "no credential", 401, "core", None),
    ("GET", "/repositories/{id}/HOOKS", "no credential", 401, "core", None),
    ("GET", "/SEARCH/users", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/SEARCH/users?q=x", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/search/USERS", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/SEARCH/commits", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/Search/Repositories?q=x", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/search/TOPICS", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/Search/Labels?q=x", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/ZEN", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/GISTS/public", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/USERS/octocat", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/USER/583231", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/USER/k%65ys", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/EMOJIS", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/repos/{org}/codebase/LABELS", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/ADVISORIES", "no credential", 404, "core", "2022-11-28"),
    ("GET", "/SEARCH/users", "bad bearer", 401, None, None),
    ("GET", "/Search/Labels?q=x", "bad bearer", 401, None, None),
    ("GET", "/USER/k%65ys", "bad bearer", 401, None, None),
    ("GET", "/AGENTS/automations", "no credential", 401, "core", None),
    ("GET", "/agents/AUTOMATIONS", "no credential", 401, "core", None),
    ("GET", "/AGENTS/automations/6", "no credential", 401, "core", None),
    ("GET", "/agents/automations/8/TASKS", "no credential", 401, "core", None),
    ("GET", "/AGENTS/automations", "bad bearer", 401, None, None),
    ("GET", "/AGENTS/automations/7", "bad bearer", 401, None, None),
    ("GET", "/agents/automations/8/TASKS", "bad bearer", 401, None, None),
]


def test_github_a_route_spelt_in_another_case_carries_the_headers_on_its_404(
    gh_client, gh_admin_h, gh_org
):
    from backlot.routers.github import RateLimitWindows

    c, _ = gh_client
    senders = {
        "no credential": {},
        "admin": gh_admin_h,
        "bad bearer": {"Authorization": "Bearer usr-not-a-real-token"},
    }
    repo_id = c.get(f"/github/repos/{gh_org}/codebase", headers=gh_admin_h).json()["id"]

    def url(path):
        return f"/github{path.replace('{org}', gh_org).replace('{id}', str(repo_id))}"

    answered, expected = {}, {}
    for method, path, sender, status, resource, echo in _SPELT_IN_ANOTHER_CASE_ROWS:
        # a window per row: the rows with no credential spend more than the 60 of one
        c.app.state.github_rate_limits = RateLimitWindows()
        headers = senders[sender]
        r = c.request(method, url(path), headers=headers)
        # a 401 carries the refusal's body, so its control is the spelling as published, sent by
        # the same sender; a 404 carries the body `/nope` gets from that sender
        control = path.lower() if status == 401 else "/nope"
        same = c.request(method, url(control), headers=headers)
        answered[(method, path, sender)] = (
            r.status_code,
            r.headers.get("x-ratelimit-resource"),
            r.headers.get("x-github-api-version-selected"),
            r.content,
        )
        expected[(method, path, sender)] = (status, resource, echo, same.content)
    assert answered == expected


#: (method, a path under `/github/agents/automations`, and what a token that resolves gets: the
#: status, media type, body, `x-ratelimit-resource`, how far the next request moves
#: `x-ratelimit-used` and `allow`): the agents backend's text `404 page not found` for an operation
#: spelt in another case (``backlot.routers.github._AUTOMATIONS_OPERATIONS``), the empty 404 with
#: no `content-type` for one automation or its tasks, whatever the id
#: (``backlot.main.answer_an_automation_or_its_tasks_with_an_empty_404``), the router's JSON 404
#: with none of the five `x-ratelimit-*` for a path or a method that names no operation, and for a
#: `HEAD` the agents backend's 405 with `Allow: GET` on an operation
#: (``backlot.errors.github.head_method_not_allowed``) and the GET's answer with no body elsewhere.
_TEXT_404 = (404, "text/plain", b"404 page not found\n", "core", 1, None)
_EMPTY_404 = (404, None, b"", "core", 1, None)
_JSON_404 = (
    404,
    "application/json",
    b'{"message":"Not Found","documentation_url":"https://docs.github.com/rest","status":"404"}',
    None,
    0,
    None,
)
_HEAD_405 = (405, None, b"", "core", 1, ("GET",))
_HEAD_TEXT_404 = (404, "text/plain", b"", "core", 1, None)
_HEAD_JSON_404 = (404, "application/json", b"", None, 0, None)
_AUTOMATIONS_ROWS = [
    ("GET", "/AGENTS/automations", _TEXT_404),
    ("GET", "/agents/AUTOMATIONS", _TEXT_404),
    ("GET", "/Agents/Automations", _TEXT_404),
    ("GET", "/AGENTS/automations/1", _TEXT_404),
    ("GET", "/agents/automations/1/TASKS", _TEXT_404),
    ("GET", "/agents/Automations/1/tasks", _TEXT_404),
    ("GET", "/agents/automations/ABC/TASKS", _TEXT_404),
    ("GET", "/agents/AUTOMATIONS/abc", _TEXT_404),
    ("GET", "/agents/automations/1", _EMPTY_404),
    ("GET", "/agents/automations/ABC", _EMPTY_404),
    ("GET", "/agents/automations/abc", _EMPTY_404),
    ("GET", "/agents/automations/ab%43", _EMPTY_404),
    ("GET", "/agents/automations/%31", _EMPTY_404),
    ("GET", "/agents/automations/available-tools", _EMPTY_404),
    ("GET", "/agents/automations/AVAILABLE-TOOLS", _EMPTY_404),
    ("GET", "/agents/automations/available-triggers", _EMPTY_404),
    ("GET", "/agents/automations/Available-Triggers", _EMPTY_404),
    ("GET", "/agents/automations/1/tasks", _EMPTY_404),
    ("GET", "/agents/automations/ABC/tasks", _EMPTY_404),
    ("GET", "/agents/automations/abc/tasks", _EMPTY_404),
    ("GET", "/agents/automations/available-tools/tasks", _EMPTY_404),
    ("GET", "/agents/automations/", _JSON_404),
    ("GET", "/agents/automations//tasks", _JSON_404),
    ("GET", "/agents/automations/9/nosuch", _JSON_404),
    ("GET", "/agents/automation%73/13", _JSON_404),
    ("GET", "/agents/automations/14/task%73", _JSON_404),
    ("GET", "/agents/%61utomations", _JSON_404),
    ("POST", "/agents/automations/3", _JSON_404),
    ("POST", "/AGENTS/automations?_=563024193", _JSON_404),
    ("HEAD", "/agents/automations", _HEAD_405),
    ("HEAD", "/agents/automations/2", _HEAD_405),
    ("HEAD", "/agents/automations/1/tasks", _HEAD_405),
    ("HEAD", "/agents/automations/available-tools", _HEAD_405),
    ("HEAD", "/AGENTS/automations", _HEAD_TEXT_404),
    ("HEAD", "/agents/AUTOMATIONS", _HEAD_TEXT_404),
    ("HEAD", "/agents/automations/1/TASKS", _HEAD_TEXT_404),
    ("HEAD", "/agents/automations/1/nosuch", _HEAD_JSON_404),
    ("HEAD", "/agents/automations/", _HEAD_JSON_404),
]


def test_github_an_agents_path_is_answered_as_the_agents_backend_answers_it(gh_client, gh_admin_h):
    """Each answer carries no version echo, with an unknown version pinned or not, and the text 404
    carries no `x-github-media-type` either."""
    c, _ = gh_client
    pinned = {**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"}
    answered, expected = {}, {}
    for method, path, answer in (*_AUTOMATIONS_ROWS, *_AGENT_REPOS_AND_TASKS_ROWS):
        for headers in (gh_admin_h, pinned):
            r = c.request(method, f"/github{path}", headers=headers)
            again = c.request(method, f"/github{path}", headers=headers)
            content_type = r.headers.get("content-type")
            if answer in (_TEXT_404, _HEAD_TEXT_404):
                assert "x-github-media-type" not in r.headers, (method, path)
            answered[(method, path, headers is pinned)] = (
                r.status_code,
                content_type.split(";")[0] if content_type else None,
                r.content,
                r.headers.get("x-ratelimit-resource"),
                int(again.headers.get("x-ratelimit-used", 0))
                - int(r.headers.get("x-ratelimit-used", 0)),
                tuple(r.headers.get_list("allow")) or None,
                r.headers.get("x-github-api-version-selected"),
            )
            expected[(method, path, headers is pinned)] = (*answer, None)
    assert answered == expected


def test_github_the_task_reads_answer_for_the_repository_the_caller_can_see(
    gh_client, gh_admin_h, gh_org, gh_user_tokens
):
    """The corpus's own repository answers the empty task list, in any case and under a decoded
    escape, and a scoped token that cannot see a repository is told nothing about it, the answers
    `backlot.routers.github._AGENT_TASK_OPERATIONS` records: the list reads the same visibility
    every repo route does (:func:`backlot.routers.github._repo_visible`), so a repository with a
    public document is served to a scoped token and one without one 404s for it, the repository's
    404 without the newline the task read's 404 keeps. Real's bodies carry `application/json` with
    no charset (:func:`backlot.routers.github.answered_by_the_agents_backend`), and a `pull_number`
    a number does not spell takes the 422 that names it, as Go's `%q` and its JSON spell the
    name."""
    c, _ = gh_client
    scoped = {"Authorization": f"Bearer {gh_user_tokens['bob@acme.com']}"}
    task_404 = (
        b'{"documentation_url":"https://docs.github.com/rest",'
        b'"error_code":"not_found","message":"not found"}\n'
    )
    task_422 = (
        b'{"documentation_url":"https://docs.github.com/rest",'
        b'"error_code":"validation_failed","errors":[{"code":"invalid"}],'
        b'"message":"Validation Failed"}\n'
    )
    merge_404 = b'{"documentation_url":"https://docs.github.com/rest","message":"Not found."}\n'

    def merge_422(name: bytes, refusal: bytes = b"invalid syntax") -> bytes:
        """Real's 422 for a `pull_number`, ``name`` as its JSON spells Go's `%q` of the value."""
        return (
            b'{"documentation_url":"https://docs.github.com/rest",'
            b'"errors":[{"code":"custom","message":"Invalid format for parameter pull_number: '
            b'error binding string parameter: strconv.ParseUint: parsing \\"'
            + name
            + b'\\": '
            + refusal
            + b'"}],"message":"Validation Failed"}'
        )

    merge_422_zero = (
        b'{"documentation_url":"https://docs.github.com/rest",'
        b'"message":"invalid agent merge PR state: repository owner/name and pull request '
        b'number are required"}\n'
    )
    rows = [
        (f"/agents/repos/{gh_org}/codebase/tasks", gh_admin_h, 200, b'{"tasks":[]}\n'),
        (f"/agents/repos/{gh_org.upper()}/CODEBASE/tasks", gh_admin_h, 200, b'{"tasks":[]}\n'),
        (f"/agents/repos/{gh_org}/codebase/t%61sks", gh_admin_h, 200, b'{"tasks":[]}\n'),
        # a repository with a public document serves the scoped caller's list too; one without one
        # is told nothing, without the newline the task read's own 404 carries
        (f"/agents/repos/{gh_org}/stated-repo/tasks", gh_admin_h, 200, b'{"tasks":[]}\n'),
        (f"/agents/repos/{gh_org}/stated-repo/tasks", scoped, 200, b'{"tasks":[]}\n'),
        (f"/agents/repos/{gh_org}/vault/tasks", scoped, 404, task_404[:-1]),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/abc/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"abc"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/a%3Cb/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"a\\u003cb"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/%C3%A9/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"\xc3\xa9"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/a%01b/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"a\\\\x01b"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/a%0Ab/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"a\\\\nb"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/a%7Fb/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"a\\\\x7fb"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/a%C2%A0b/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"a\\\\u00a0b"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/a%E2%80%A8b/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"a\\\\u2028b"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/a%22b%5Cc/agent-merge",
            gh_admin_h,
            422,
            merge_422(b'a\\\\\\"b\\\\\\\\c'),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/{'9' * 4301}/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"9" * 4301, b"value out of range"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/18446744073709551616/agent-merge",
            gh_admin_h,
            422,
            merge_422(b"18446744073709551616", b"value out of range"),
        ),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/0/agent-merge",
            gh_admin_h,
            422,
            merge_422_zero,
        ),
        (f"/agents/repos/{gh_org}/codebase/pulls/1/agent-merge", gh_admin_h, 404, merge_404),
        (f"/agents/repos/{gh_org}/codebase/pulls/007/agent-merge", gh_admin_h, 404, merge_404),
        (
            f"/agents/repos/{gh_org}/codebase/pulls/18446744073709551615/agent-merge",
            gh_admin_h,
            404,
            merge_404,
        ),
        (
            f"/agents/repos/{gh_org}/codebase/tasks/00000000-0000-0000-0000-000000000000",
            gh_admin_h,
            404,
            task_404,
        ),
        # each spelling ``backlot.routers.github._TASK_ID`` takes names a task real stores none of;
        # a spelling that is no UUID takes the 422
        ("/agents/tasks/00000000-0000-0000-0000-000000000000", gh_admin_h, 404, task_404),
        ("/agents/tasks/{00000000-0000-0000-0000-000000000000}", gh_admin_h, 404, task_404),
        ("/agents/tasks/(00000000-0000-0000-0000-000000000000)", gh_admin_h, 404, task_404),
        ("/agents/tasks/x00000000-0000-0000-0000-000000000000x", gh_admin_h, 404, task_404),
        ("/agents/tasks/%C3%A900000000-0000-0000-0000-000000000000", gh_admin_h, 422, task_422),
        (
            "/agents/tasks/urn:uu%C4%B1d:00000000-0000-0000-0000-000000000000",
            gh_admin_h,
            422,
            task_422,
        ),
        (
            "/agents/tasks/urn:uuid:00000000-0000-0000-0000-000000000000",
            gh_admin_h,
            404,
            task_404,
        ),
        (
            "/agents/tasks/URN:UUID:00000000-0000-0000-0000-000000000000",
            gh_admin_h,
            404,
            task_404,
        ),
        ("/agents/tasks/00000000000000000000000000000000", gh_admin_h, 404, task_404),
        (
            "/agents/tasks/00000000_0000_0000_0000_000000000000",
            gh_admin_h,
            422,
            task_422,
        ),
    ]
    for path, headers, status, body in rows:
        for sent in (headers, {**headers, "X-GitHub-Api-Version": "1999-01-01"}):
            r = c.get(f"/github{path}", headers=sent)
            assert (r.status_code, r.content) == (status, body), (path, sent)
            assert r.headers["content-type"] == "application/json", (path, sent)
            assert "x-github-media-type" not in r.headers, (path, sent)
            assert r.headers["x-ratelimit-resource"] == "core", (path, sent)
            assert "x-github-api-version-selected" not in r.headers, (path, sent)


#: (method, a path under `/github/agents/repos` or `/github/agents/tasks`, and what a token that
#: resolves gets, in the columns of `_AUTOMATIONS_ROWS`): the router's JSON 404 with the five
#: `x-ratelimit-*` on `core` for an operation the baseline lists as missing, but on automation
#: tags, on a repository's automations, on its task creation and a pull's agent-merge writes, and
#: on the five task and agent-merge `GET`s, the answers
#: ``backlot.routers.github._AGENT_TAG_OPERATIONS``,
#: ``backlot.routers.github._AGENT_AUTOMATION_OPERATIONS``,
#: ``backlot.routers.github._AGENT_MISSION_CONTROL_OPERATIONS`` and
#: ``backlot.routers.github._AGENT_TASK_OPERATIONS`` record — the last the empty task list, the 422
#: a task id or a `pull_number` real refuses, and its own 404s, as that data's comment measures
#: them, with the repository of these rows one the corpus does not hold; the agents backend's text
#: `404 page not found` for a path no operation names or an operation spelt in another case; and
#: for a `HEAD` the agents backend's 405 with the `Allow` lines of
#: ``backlot.routers.github._AGENT_HEAD_ALLOW`` and the GET's answer with no body elsewhere.
_JSON_404_CORE = (
    404,
    "application/json",
    b'{"message":"Not Found","documentation_url":"https://docs.github.com/rest","status":"404"}',
    "core",
    1,
    None,
)
#: A repository's automations, listed or one by id or name, and an automation's revisions, to a
#: token with no Copilot license: the agents backend's own `not found`, where the router's 404 names
#: itself `Not Found` and states its `status`
#: (``backlot.routers.github._AGENT_AUTOMATION_OPERATIONS``).
_AUTOMATION_NOT_FOUND_404 = (
    404,
    "application/json",
    b'{"documentation_url":"https://docs.github.com/rest","message":"not found"}\n',
    "core",
    1,
    None,
)
_AUTOMATION_TASKS_NOT_FOUND_404 = (
    404,
    "application/json",
    (
        b'{"documentation_url":"https://docs.github.com/rest",'
        b'"error_code":"automation_not_found",'
        b'"message":"Automation not found or you do not have access"}\n'
    ),
    "core",
    1,
    None,
)
#: A repository's automation configuration on a repository the caller cannot see, or that does not
#: exist (``backlot.routers.github.automation_configuration``).
_REPOSITORY_NOT_FOUND_404 = (
    404,
    "application/json",
    b'{"documentation_url":"https://docs.github.com/rest","message":"Repository not found"}\n',
    "core",
    1,
    None,
)
#: The answers of the five task and agent-merge `GET`s a token that resolves gets, as
#: `backlot.routers.github._AGENT_TASK_OPERATIONS` records them, in the
#: columns of `_AUTOMATIONS_ROWS`, for the repository of the rows that hold one: the corpus's
#: spelling decides, so `psf/requests` below is one the corpus does not hold.
_TASKS_EMPTY_200 = (200, "application/json", b'{"tasks":[]}\n', "core", 1, None)
_TASK_NOT_FOUND_404 = (
    404,
    "application/json",
    (
        b'{"documentation_url":"https://docs.github.com/rest",'
        b'"error_code":"not_found","message":"not found"}\n'
    ),
    "core",
    1,
    None,
)
_REPO_TASKS_NOT_FOUND_404 = (
    404,
    "application/json",
    (
        b'{"documentation_url":"https://docs.github.com/rest",'
        b'"error_code":"not_found","message":"not found"}'
    ),
    "core",
    1,
    None,
)
_TASK_VALIDATION_422 = (
    422,
    "application/json",
    (
        b'{"documentation_url":"https://docs.github.com/rest",'
        b'"error_code":"validation_failed","errors":[{"code":"invalid"}],'
        b'"message":"Validation Failed"}\n'
    ),
    "core",
    1,
    None,
)
_AGENT_MERGE_NOT_FOUND_404 = (
    404,
    "application/json",
    b'{"documentation_url":"https://docs.github.com/rest","message":"Not found."}\n',
    "core",
    1,
    None,
)
_HEAD_405_GET_POST = (405, None, b"", "core", 1, ("GET", "POST"))
_HEAD_405_GET_PATCH_DELETE = (405, None, b"", "core", 1, ("GET", "PATCH", "DELETE"))
_HEAD_405_DELETE_GET_PATCH = (405, None, b"", "core", 1, ("DELETE", "GET", "PATCH"))
_HEAD_405_GET = (405, None, b"", "core", 1, ("GET",))
_HEAD_405_DELETE_GET_PUT = (405, None, b"", "core", 1, ("DELETE", "GET", "PUT"))
_HEAD_405_GET_PATCH = (405, None, b"", "core", 1, ("GET", "PATCH"))
_405_DELETE_PUT = (405, None, b"", "core", 1, ("DELETE", "PUT"))
_COPILOT_403 = (403, "application/json", _COPILOT, "core", 1, None)
_COPILOT_MISSION_CONTROL_403 = (403, "application/json", _COPILOT, "mission_control", 1, None)
_AGENT_REPOS_AND_TASKS_ROWS = [
    ("GET", "/agents/repos/psf/requests/automations", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/available-tools", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/available-triggers", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/1", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/2", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/abc", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/1/revisions", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/1/revisions/1", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/1/tasks", _AUTOMATION_TASKS_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/configuratio", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/CONFIGURATION", _AUTOMATION_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/automations/configuration", _REPOSITORY_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/pulls/1/agent-merge", _AGENT_MERGE_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/tasks", _REPO_TASKS_NOT_FOUND_404),
    ("GET", "/agents/repos/psf/requests/tasks/1", _TASK_VALIDATION_422),
    ("GET", "/agents/tasks", _TASKS_EMPTY_200),
    ("GET", "/agents/tasks/1", _TASK_VALIDATION_422),
    ("GET", "/agents/repos/psf/requests/automation-tags", _EMPTY_404),
    ("GET", "/agents/repos/psf/requests/automation-tags/1", _EMPTY_404),
    ("GET", "/agents/repos/psf/requests/automation-tags/abc", _EMPTY_404),
    ("GET", "/agents/repos/nosuch-owner-q7x/nosuch/automation-tags", _EMPTY_404),
    ("GET", "/agents/repos/psf/requests/automations/1/tags/1", _405_DELETE_PUT),
    ("GET", "/agents/repos/psf/requests/automations/abc/tags/xyz", _405_DELETE_PUT),
    ("GET", "/agents/repos/psf/requests/nosuch", _TEXT_404),
    ("GET", "/agents/tasks/1/nosuch", _TEXT_404),
    ("GET", "/AGENTS/repos/psf/requests/tasks", _TEXT_404),
    ("GET", "/agents/REPOS/psf/requests/tasks", _TEXT_404),
    ("GET", "/agents/repos/psf/requests/automation-tags/", _TEXT_404),
    ("GET", "/agents/repos/psf/requests/AUTOMATION-TAGS", _TEXT_404),
    ("GET", "/agents/repos/psf/requests/automation-tags/1/nosuch", _TEXT_404),
    ("GET", "/agents/repos/psf/requests/automations/1/tags", _TEXT_404),
    ("HEAD", "/agents/repos/psf/requests/automations", _HEAD_405_GET_POST),
    ("HEAD", "/agents/repos/psf/requests/automations/available-tools", _HEAD_405_GET_PATCH_DELETE),
    (
        "HEAD",
        "/agents/repos/psf/requests/automations/available-triggers",
        _HEAD_405_GET_PATCH_DELETE,
    ),
    ("HEAD", "/agents/repos/psf/requests/automations/1", _HEAD_405_DELETE_GET_PATCH),
    ("HEAD", "/agents/repos/psf/requests/automations/2", _HEAD_405_DELETE_GET_PATCH),
    ("HEAD", "/agents/repos/psf/requests/automations/configuration", _HEAD_405_DELETE_GET_PATCH),
    ("HEAD", "/agents/repos/psf/requests/automations/1/revisions", _HEAD_405_GET),
    ("HEAD", "/agents/repos/psf/requests/automations/1/revisions/1", _HEAD_405_GET),
    ("HEAD", "/agents/repos/psf/requests/automations/1/tasks", _HEAD_405_GET_POST),
    ("HEAD", "/agents/repos/psf/requests/pulls/1/agent-merge", _HEAD_405_DELETE_GET_PUT),
    ("HEAD", "/agents/repos/psf/requests/tasks", _HEAD_405_GET_POST),
    ("HEAD", "/agents/repos/psf/requests/tasks/1", _HEAD_405_GET_PATCH),
    ("HEAD", "/agents/tasks", _HEAD_405_GET_POST),
    ("HEAD", "/agents/tasks/1", _HEAD_405_DELETE_GET_PATCH),
    ("HEAD", "/agents/repos/psf/requests/automation-tags", _HEAD_405_GET_POST),
    ("HEAD", "/agents/repos/psf/requests/automation-tags/1", _HEAD_405_DELETE_GET_PATCH),
    ("HEAD", "/agents/repos/psf/requests/automation-tags/abc", _HEAD_405_DELETE_GET_PATCH),
    ("HEAD", "/agents/repos/psf/requests/automations/1/tags/1", _405_DELETE_PUT),
    ("HEAD", "/agents/repos/psf/requests/automations/abc/tags/xyz", _405_DELETE_PUT),
    ("HEAD", "/agents/repos/psf/requests/nosuch", _HEAD_TEXT_404),
    ("HEAD", "/agents/tasks/1/nosuch", _HEAD_TEXT_404),
    ("HEAD", "/AGENTS/repos/psf/requests/tasks", _HEAD_TEXT_404),
    ("HEAD", "/agents/REPOS/psf/requests/tasks", _HEAD_TEXT_404),
    ("POST", "/agents/repos/psf/requests/automations", _COPILOT_403),
    ("PATCH", "/agents/repos/psf/requests/automations/1", _COPILOT_403),
    ("DELETE", "/agents/repos/psf/requests/automations/1", _COPILOT_403),
    ("PATCH", "/agents/repos/psf/requests/automations/configuration", _COPILOT_403),
    ("POST", "/agents/repos/psf/requests/automations/1/tasks", _COPILOT_403),
    ("POST", "/agents/repos/psf/requests/automation-tags", _COPILOT_403),
    ("PATCH", "/agents/repos/psf/requests/automation-tags/1", _COPILOT_403),
    ("DELETE", "/agents/repos/psf/requests/automation-tags/1", _COPILOT_403),
    ("PUT", "/agents/repos/psf/requests/automations/1/tags/1", _COPILOT_403),
    ("DELETE", "/agents/repos/psf/requests/automations/1/tags/1", _COPILOT_403),
    ("POST", "/agents/repos/psf/requests/automation-tags/1", _COPILOT_403),
    ("PUT", "/agents/repos/psf/requests/automation-tags", _COPILOT_403),
    ("PATCH", "/agents/repos/psf/requests/automations/1/tags/1", _COPILOT_403),
    ("POST", "/agents/repos/psf/requests/tasks", _COPILOT_MISSION_CONTROL_403),
    ("PUT", "/agents/repos/psf/requests/pulls/1/agent-merge", _COPILOT_MISSION_CONTROL_403),
    ("DELETE", "/agents/repos/psf/requests/pulls/1/agent-merge", _COPILOT_MISSION_CONTROL_403),
]


#: (method, path, the body) of the agents backend's own JSON answers to a token that resolves, each
#: measured with `content-type: application/json` and none of the charset the rest of the API
#: carries (``backlot.routers.github.answered_by_the_agents_backend``): the 403
#: `copilot_plan_required` on a write under either family, an operation of the baseline or a path no
#: operation names, and the 404 `not found` on a repository's automations.
_AGENT_BACKEND_JSON = [
    ("POST", "/agents/repos/psf/requests/automations", _COPILOT),
    ("PATCH", "/agents/repos/psf/requests/automations/1", _COPILOT),
    ("DELETE", "/agents/repos/psf/requests/automations/1", _COPILOT),
    ("POST", "/agents/repos/psf/requests/automations/1/tasks", _COPILOT),
    ("POST", "/agents/tasks", _COPILOT),
    ("PATCH", "/agents/tasks/1", _COPILOT),
    ("DELETE", "/agents/tasks/1", _COPILOT),
    ("GET", "/agents/repos/psf/requests/automations", _AUTOMATION_NOT_FOUND_404[2]),
    ("GET", "/agents/repos/psf/requests/automations/1", _AUTOMATION_NOT_FOUND_404[2]),
    ("GET", "/agents/repos/psf/requests/automations/available-tools", _AUTOMATION_NOT_FOUND_404[2]),
    ("GET", "/agents/repos/psf/requests/automations/1/revisions/1", _AUTOMATION_NOT_FOUND_404[2]),
    (
        "GET",
        "/agents/repos/psf/requests/automations/1/tasks",
        _AUTOMATION_TASKS_NOT_FOUND_404[2],
    ),
    ("POST", "/agents/repos/psf/requests/automation-tags", _COPILOT),
    ("PATCH", "/agents/repos/psf/requests/automation-tags/1", _COPILOT),
    ("DELETE", "/agents/repos/psf/requests/automation-tags/1", _COPILOT),
    ("PUT", "/agents/repos/psf/requests/automations/1/tags/1", _COPILOT),
    ("DELETE", "/agents/repos/psf/requests/automations/1/tags/1", _COPILOT),
    ("POST", "/agents/repos/psf/requests/automations/1/tags", _COPILOT),
    ("PATCH", "/agents/repos/psf/requests/automations/1/tags/1", _COPILOT),
    ("POST", "/agents/repos/psf/requests/automation-tags/1", _COPILOT),
    ("PUT", "/agents/repos/psf/requests/automation-tags", _COPILOT),
]


@pytest.mark.parametrize("method, path, body", _AGENT_BACKEND_JSON)
def test_github_the_agents_backend_json_carries_no_charset(
    gh_client, gh_admin_h, method, path, body
):
    """The agents backend's own JSON answers carry `application/json` with no charset, compared as
    the whole string, where the 401 the gateway gives the same path with no credential carries it
    (:func:`backlot.routers.github.answered_by_the_agents_backend`). The rows of
    `_AGENT_REPOS_AND_TASKS_ROWS` above read the type before the `;`, so this one reads the whole
    header."""
    c, _ = gh_client
    url = f"/github{path}"
    for headers in (gh_admin_h, {**gh_admin_h, "X-GitHub-Api-Version": "1999-01-01"}):
        r = c.request(
            method, url, headers=headers, content=b"{}" if method in ("POST", "PATCH") else None
        )
        assert (r.status_code, r.content) == (403 if body is _COPILOT else 404, body), (
            path,
            headers,
        )
        assert r.headers["content-type"] == "application/json", (path, headers)
        assert "x-github-media-type" not in r.headers, (path, headers)
        assert r.headers["x-ratelimit-resource"] == "core", (path, headers)
    anonymous = c.request(method, url)
    assert anonymous.status_code == 401, path
    assert anonymous.headers["content-type"] == "application/json; charset=utf-8", path


def test_github_a_repositorys_automation_configuration_is_served_on_a_repo_the_caller_sees(
    tmp_path,
):
    """`GET …/automations/configuration` answers each caller on a repository it can see as real
    answers an account with no Copilot license, counted on `core`, whatever the case of the owner
    and repository, and with the agents backend's `Repository not found` on one it cannot see or
    that does not exist (``backlot.routers.github.automation_configuration``). With no credential
    or a bad one it is the gateway's 401, and a `HEAD` on a repository the caller can see is the
    405 of the automation-by-id row."""
    settings = build_corpus(tmp_path, _GH_CONTAINER_ONLY_DOCS)
    with client_for(settings, reload=True) as c:
        org = c.get("/_meta/users").json()["org"]
        tokens = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        admin = {"Authorization": f"Bearer {tokens['admin_token']}"}
        ava = {"Authorization": f"Bearer {tok(tokens, 'ava@acme.com')}"}
        configuration = (
            b'{"allow_read_access_triggers":false,"automations_enabled":false,'
            b'"can_manage_automations":false,"require_trigger_scoped_writes":false}\n'
        )
        got = {}
        for who, headers, repo in (
            ("admin", admin, "pipeline"),
            ("admin", admin, "DOCS-SITE"),
            ("admin", admin, "docs-site"),
            ("admin", admin, "nosuch"),
            ("ava", ava, "docs-site"),
            ("ava", ava, "pipeline"),
            ("ava", ava, "nosuch"),
        ):
            owner = org.upper() if repo.isupper() else org
            url = f"/github/agents/repos/{owner}/{repo}/automations/configuration"
            r = c.get(url, headers=headers)
            again = c.get(url, headers=headers)
            assert int(again.headers["x-ratelimit-used"]) == int(r.headers["x-ratelimit-used"]) + 1
            got[who, repo] = (
                r.status_code,
                r.content,
                r.headers["content-type"],
                r.headers.get("cache-control"),
                r.headers["x-ratelimit-resource"],
            )
        served = (200, configuration, "application/json", "private, no-store", "core")
        refused = (404, _REPOSITORY_NOT_FOUND_404[2], "application/json", None, "core")
        assert got == {
            ("admin", "pipeline"): served,
            ("admin", "DOCS-SITE"): served,
            ("admin", "docs-site"): served,
            ("admin", "nosuch"): refused,
            ("ava", "docs-site"): served,
            ("ava", "pipeline"): refused,
            ("ava", "nosuch"): refused,
        }
        url = f"/github/agents/repos/{org}/docs-site/automations/configuration"
        for headers, message in (
            ({}, "Requires authentication"),
            ({"Authorization": "Bearer nope"}, "Bad credentials"),
        ):
            r = c.get(url, headers=headers)
            assert (r.status_code, r.json()["message"]) == (401, message), headers
        head = c.head(url, headers=admin)
        assert (head.status_code, head.content, head.headers.get_list("allow")) == (
            405,
            b"",
            ["DELETE", "GET", "PATCH"],
        )


def test_github_the_mission_control_writes_share_a_window_of_a_minute(tmp_path):
    """The three writes answer what ``backlot.routers.github.MISSION_CONTROL_RATE_LIMIT_WINDOW``
    records of real."""
    with corpus_client(tmp_path, []) as (c, s):
        h = {"Authorization": f"Bearer {s.admin_token}"}
        base = "/github/agents/repos/psf/requests"
        writes = [
            ("POST", f"{base}/tasks", b"{}"),
            ("PUT", f"{base}/pulls/1/agent-merge", b"{}"),
            ("DELETE", f"{base}/pulls/1/agent-merge", None),
        ]
        for expected_used, (method, url, body) in enumerate(writes, start=1):
            r = c.request(method, url, headers=h, content=body)
            assert r.status_code == 403
            assert r.headers["x-ratelimit-resource"] == "mission_control"
            assert r.headers["x-ratelimit-limit"] == "60"
            assert r.headers["x-ratelimit-used"] == str(expected_used)
            assert 0 < int(r.headers["x-ratelimit-reset"]) - time.time() <= 60


@pytest.mark.parametrize("headers", _COUNTED_TOKEN_SHAPED)
@pytest.mark.parametrize(
    "path", ["rate_limit", "user/repos", "repos/{org}/gateway", "zen", "repos/{org}/gateway/teams"]
)
def test_github_a_counted_basic_token_shape_is_bad_credentials_on_each_route(
    gh_client, gh_org, headers, path
):
    """A `Basic` value naming forty lower-case hexadecimal digits, or `GHP_` and 36 letters, is
    real's "Bad credentials" on each route, with the five `x-ratelimit-*` at `limit: 60` and no
    version echo, pinned or not: the measurement on `backlot.auth.github_credential`."""
    c, _ = gh_client
    url = f"/github/{path.format(org=gh_org)}"
    for extra in ({}, _V1999):
        r = c.get(url, headers={**headers, **extra})
        assert (r.status_code, r.json()["message"]) == (401, "Bad credentials"), extra
        assert r.headers.get("x-github-api-version-selected") is None
        assert r.headers["x-ratelimit-limit"] == "60"


def test_github_a_counted_basic_token_shape_as_a_bearer_has_no_window(gh_client):
    """The same forty digits after `Bearer` are the 401 with none of the five, as any bearer that
    does not resolve is (see `backlot.auth.github_basic_token_counted`)."""
    c, _ = gh_client
    r = c.get("/github/rate_limit", headers={"Authorization": "Bearer " + "a" * 40})
    assert (r.status_code, r.json()["message"]) == (401, "Bad credentials")
    assert "x-ratelimit-limit" not in r.headers


@pytest.mark.parametrize("headers", _COUNTED_TOKEN_SHAPED)
@pytest.mark.parametrize(
    "method, path, pinned, resource, limit, counted",
    [
        ("PATCH", "repos/{org}/gateway", False, "core", "60", True),
        ("PUT", "teams/1/repos/{org}/gateway", False, "core", "60", True),
        ("DELETE", "user/keys/1", False, "core", "60", True),
        ("POST", "repos/{org}/gateway/forks", False, "core", "60", True),
        ("GET", "orgs/{org}/teams", False, "core", "60", True),
        ("GET", "repos/{org}/gateway/collaborators", False, "core", "60", True),
        ("GET", "repos/{org}/gateway/branches/main/protection", False, "core", "60", True),
        ("GET", "search/issues?q=x", False, "search", "10", True),
        ("GET", "search/issues?q=x", True, "search", "10", True),
        ("GET", "search/code?q=x", False, "code_search", "0", False),
        ("GET", "search/code?q=x", True, "code_search", "0", False),
        ("DELETE", "installation/token", False, "core", "60", False),
    ],
)
def test_github_a_counted_basic_token_shape_carries_each_rows_window(
    gh_client, gh_org, headers, method, path, pinned, resource, limit, counted
):
    """The two shapes are real's 401 "Bad credentials" with the five and no version echo on each
    row, and counted on each but code search and `DELETE /installation/token` (see
    `backlot.routers.github.refused_without_a_window`)."""
    c, _ = gh_client
    url = f"/github/{path.format(org=gh_org)}"
    extra = {"X-GitHub-Api-Version": "1999-01-01"} if pinned else {}
    first = c.request(method, url, headers={**headers, **extra})
    second = c.request(method, url, headers={**headers, **extra})
    for r in (first, second):
        assert (r.status_code, r.json()["message"]) == (401, "Bad credentials")
        assert r.headers.get("x-github-api-version-selected") is None
        assert (r.headers["x-ratelimit-limit"], r.headers["x-ratelimit-resource"]) == (
            limit,
            resource,
        )
    step = int(second.headers["x-ratelimit-used"]) - int(first.headers["x-ratelimit-used"])
    assert step == (1 if counted else 0)


#: `Authorization` values real reads as no credential, as `rate_limit_caller` keys them apart
_UNPARSEABLE = ["Basic eDp5", "Digest x", "Foo bar", "Basic\teDp5"]


@pytest.mark.parametrize("value", _UNPARSEABLE)
def test_github_rate_limit_reports_an_unparseable_callers_code_search_at_zero(gh_client, value):
    """`GET /rate_limit` reports such a caller's `code_search` as a window of its own at `limit: 0`,
    a minute long, beside `core` at 60, in the token's order (see
    `backlot.routers.github.rate_limit_window` and `_RESOURCE_ORDER`)."""
    from backlot.routers import github as gh

    c, _ = gh_client
    r = c.get("/github/rate_limit", headers={"Authorization": value})
    assert r.status_code == 200
    resources = r.json()["resources"]
    code_search = resources["code_search"]
    assert {k: code_search[k] for k in ("limit", "used", "remaining")} == {
        "limit": 0,
        "used": 0,
        "remaining": 0,
    }
    assert code_search["reset"] - time.time() <= gh.SEARCH_RATE_LIMIT_WINDOW
    assert resources["core"]["limit"] == 60
    assert list(resources) == ["core", "search", "code_search"]


@pytest.mark.parametrize(
    "value, extra",
    [
        ("Basic eDp5", {}),
        ("Basic Zm9vOmJhcg==", {}),
        ("Basic eDp5", {"X-GitHub-Api-Version": "1999-01-01"}),
        ("Basic eDp5", {"X-GitHub-Api-Version": "2022-11-28"}),
    ],
)
def test_github_code_search_answers_an_unparseable_caller_from_its_zero_window(
    gh_client, value, extra
):
    """Code search refuses a `Basic` value naming no token with the 403 of its `code_search` window
    at `limit: 0`, with no version echo and nothing counted in `core` (see
    `backlot.routers.github.rate_limit_refusal`)."""
    from backlot.routers import github as gh

    c, _ = gh_client
    headers = {"Authorization": value, **extra}
    core = c.get("/github/rate_limit", headers={"Authorization": value}).json()["resources"]["core"]
    for params in ({"q": "x"}, {}):
        r = c.get("/github/search/code", params=params, headers=headers)
        assert r.status_code == 403
        assert r.json()["message"].startswith("API rate limit exceeded for testclient. (But")
        assert r.headers.get("x-github-api-version-selected") is None
        five = _ratelimit(r)
        assert int(five.pop("reset")) - time.time() <= gh.SEARCH_RATE_LIMIT_WINDOW
        assert five == {"limit": "0", "remaining": "0", "used": "0", "resource": "code_search"}
        assert (r.json()["documentation_url"], r.json()["status"]) == (
            gh.BASIC_RATE_LIMIT_EXCEEDED_DOCS,
            "403",
        )
    after = c.get("/github/rate_limit", headers={"Authorization": value}).json()["resources"]
    assert after["core"]["used"] == core["used"]


@pytest.mark.parametrize(
    "value, path, docs",
    [
        ("Basic eDp5", "/github/repos/psf/gateway", "BASIC_RATE_LIMIT_EXCEEDED_DOCS"),
        ("Basic eDp5", "/github/user/repos", "BASIC_RATE_LIMIT_EXCEEDED_DOCS"),
        ("Basic eDp5", "/github/search/issues?q=x", "BASIC_RATE_LIMIT_EXCEEDED_DOCS"),
        ("Basic eDp5", "/github/agents/repos/1/1/tasks/1", "BASIC_RATE_LIMIT_EXCEEDED_DOCS"),
        ("Digest x", "/github/repos/psf/gateway", "TOKEN_RATE_LIMIT_EXCEEDED_DOCS"),
        ("Digest x", "/github/search/issues?q=x", "TOKEN_RATE_LIMIT_EXCEEDED_DOCS"),
        ("Foo bar", "/github/repos/psf/gateway", "TOKEN_RATE_LIMIT_EXCEEDED_DOCS"),
        ("Bearer\tnope", "/github/repos/psf/gateway", "TOKEN_RATE_LIMIT_EXCEEDED_DOCS"),
        (
            "Basic\t" + base64.b64encode(b"x:" + b"a" * 40).decode(),
            "/github/repos/psf/gateway",
            "TOKEN_RATE_LIMIT_EXCEEDED_DOCS",
        ),
    ],
)
def test_github_an_unparseable_callers_spent_window_403_carries_the_tokens_sentence(
    tmp_path, monkeypatch, value, path, docs
):
    """Once the window such values share is spent, its 403 is the anonymous caller's sentence and
    then the token's, with a `status` and the `documentation_url` of the value's kind, on `core`
    and on `search` alike, and `application/json; charset=utf-8` on an agent family's path as on
    the rest."""
    from backlot.routers import github as gh

    with corpus_client(tmp_path, []) as (c, _):
        monkeypatch.setitem(
            gh.RATE_LIMITS, "core", gh._ResourceLimit(1, 5000, gh.RATE_LIMIT_WINDOW)
        )
        monkeypatch.setitem(
            gh.RATE_LIMITS, "search", gh._ResourceLimit(1, 30, gh.SEARCH_RATE_LIMIT_WINDOW)
        )
        assert c.get("/github/user/repos").status_code == 401
        anonymous = c.get("/github/user/repos")
        assert anonymous.status_code == 403
        for spending in ("/github/user/repos", "/github/search/issues?q=x"):
            spent = c.get(spending, headers={"Authorization": "Foo bar"})
            assert _ratelimit(spent)["used"] == "1"
        r = c.get(path, headers={"Authorization": value})
        assert r.status_code == 403
        _assert_unparseable_refusal(r, anonymous, getattr(gh, docs))
        assert r.headers["content-type"] == "application/json; charset=utf-8"


def test_github_repository_id_leading_integer(gh_client, gh_admin_h):
    """Spellings of a repository id, each answered as real answered it
    (``backlot.routers.github.canonical_id_path``)."""
    c, _ = gh_client
    rid = synth.github_user_id("codebase")
    repository = c.get(f"/github/repositories/{rid}", headers=gh_admin_h).json()
    assert repository["name"] == "codebase"
    branch = c.get(f"/github/repositories/{rid}/branches/main", headers=gh_admin_h).json()
    assert branch["name"] == "main"
    unrouted = {
        "message": "Not Found",
        "documentation_url": "https://docs.github.com/rest",
        "status": "404",
    }
    absent = {
        "message": "Not Found",
        "documentation_url": "https://docs.github.com/rest/repos/repos#get-a-repository",
        "status": "404",
    }
    rows = {
        **{
            f"{before}{rid}": (200, repository)
            for before in ("0", "%20", "%20%20", "%09", "%0A", "%0B", "%0C", "%0D", "%2B", "%20%2B")
        },
        f"0d{rid}": (200, repository),
        f"0D{rid}": (200, repository),
        f"{rid:_}": (200, repository),
        f"{rid}_": (200, repository),
        f"{rid}x": (200, repository),
        f"{rid}.5": (200, repository),
        f"{rid}%2Fbranches": (200, repository),
        f"{rid}%C2%B2": (200, repository),
        f"{rid}%D9%A3": (200, repository),
        f"x{rid}": (404, absent),
        f"-{rid}": (404, absent),
        f"_{rid}": (404, absent),
        f"%2B%20{rid}": (404, absent),
        f"%C2%A0{rid}": (404, absent),
        f"{rid:_}".replace("_", "__"): (404, absent),
        f"0{rid}/branches/main": (200, branch),
        f"%20{rid}/branches/main": (404, unrouted),
        f"%2B{rid}/branches/main": (404, unrouted),
        f"0d{rid}/branches/main": (404, unrouted),
        f"{rid:_}/branches/main": (404, unrouted),
        f"{rid}x/branches/main": (404, unrouted),
        f"{rid}%2Fx/branches/main": (404, unrouted),
        f"{rid}%C2%B2/branches/main": (404, unrouted),
        f"{rid}%D9%A3/branches/main": (404, unrouted),
        f"x{rid}/branches/main": (404, unrouted),
    }
    answered = {}
    for rest in rows:
        r = c.get(f"/github/repositories/{rest}", headers=gh_admin_h)
        answered[rest] = (r.status_code, r.json())
    assert answered == rows


def test_github_organization_id_canonicalization(gh_client, gh_admin_h):
    c, _ = gh_client
    oid = synth.github_user_id("acme")
    organization = c.get(f"/github/organizations/{oid}", headers=gh_admin_h).json()
    assert organization["login"] == "acme"
    repos = c.get(f"/github/organizations/{oid}/repos", headers=gh_admin_h).json()
    assert len(repos) > 0
    unrouted = {
        "message": "Not Found",
        "documentation_url": "https://docs.github.com/rest",
        "status": "404",
    }
    absent = {
        "message": "Not Found",
        "documentation_url": "https://docs.github.com/rest/orgs/orgs#get-an-organization",
        "status": "404",
    }
    rows = {
        f"{oid}x": (200, organization),
        f"0{oid}": (200, organization),
        f"%20{oid}": (200, organization),
        f"%20{oid}x": (200, organization),
        f"%0A{oid}": (200, organization),
        f"%2B{oid}": (200, organization),
        f"0d{oid}": (200, organization),
        f"{oid:_}": (200, organization),
        f"x{oid}": (404, absent),
        f"0{oid}/repos": (200, repos),
        f"%20{oid}/repos": (404, unrouted),
        f"{oid}x/repos": (404, unrouted),
        f"x{oid}/repos": (404, unrouted),
    }
    answered = {}
    for rest in rows:
        r = c.get(f"/github/organizations/{rest}", headers=gh_admin_h)
        answered[rest] = (r.status_code, r.json())
    assert answered == rows


_VALIDATED_VARY = (
    "Accept, Authorization, Cookie, X-GitHub-OTP,Accept-Encoding, Accept, X-Requested-With"
)
_CONTENTS_VARY = (
    "Accept, Authorization, Cookie, X-GitHub-OTP, Accept-Encoding, Accept, X-Requested-With"
)

# The repository, its issue and tag listings and a contents file carry an `etag`, their `vary`
# and, on all but the issue listing, a `last-modified`, and a matching conditional request, `GET`
# or `HEAD`, is an empty 304 that keeps them, has none of the headers
# `backlot.routers.github.NOT_MODIFIED_DROPS` names and leaves `x-ratelimit-used` where it was.
# The measurement is the one `backlot.routers.github.validators`, `is_not_modified` and
# `rate_limit_headers` record: an `If-None-Match` of the answer's own `etag` or `*` drew the 304
# on all four, an `If-Modified-Since` at or after the `last-modified` drew it where there was one,
# and `"bogus"`, `garbage` and a date of 1990 drew the 200; the last column is what an empty
# `If-None-Match` beside a date of 2099 drew. The two listings are of repositories with a second
# page, so their 200 carries a `link`.
_VALIDATED_ROUTES = [
    pytest.param("codebase", True, _VALIDATED_VARY, 200, id="repository"),
    pytest.param("diffable/issues?per_page=1", False, _VALIDATED_VARY, 200, id="issues"),
    pytest.param("stated-repo/tags?per_page=1", True, _VALIDATED_VARY, 200, id="tags"),
    pytest.param("codebase/contents/README.md", True, _CONTENTS_VARY, 304, id="contents file"),
]


@pytest.mark.parametrize("rest, has_last_modified, vary, empty_none_match", _VALIDATED_ROUTES)
def test_github_a_matching_conditional_request_is_an_empty_304(
    gh_client, gh_admin_h, gh_org, rest, has_last_modified, vary, empty_none_match
):
    c, _ = gh_client
    gh_admin_h = {**gh_admin_h, "Accept-Encoding": "identity"}
    url = f"/github/repos/{gh_org}/{rest}"
    answer = c.get(url, headers=gh_admin_h)
    assert answer.status_code == 200
    etag = answer.headers["etag"]
    assert re.fullmatch(r'"[0-9a-f]{40}"|"[0-9a-f]{64}"', etag)
    assert answer.headers["vary"] == vary
    assert ("last-modified" in answer.headers) is has_last_modified
    again = c.get(url, headers=gh_admin_h)
    assert again.headers["etag"] == etag
    used = again.headers["x-ratelimit-used"]

    matching = [
        {"If-None-Match": etag},
        {"If-None-Match": f"W/{etag}"},
        {"If-None-Match": f'"bogus", {etag}'},
        {"If-None-Match": "*"},
    ]
    if has_last_modified:
        matching += [
            {"If-Modified-Since": answer.headers["last-modified"]},
            {"If-Modified-Since": "Sat, 03 Oct 2099 00:00:00 GMT"},
        ]
    for sent in matching:
        r = c.get(url, headers={**gh_admin_h, **sent})
        assert (r.status_code, r.content, sent) == (304, b"", sent)
        assert [
            name
            for name in ("content-length", "content-type", "link", "x-github-media-type")
            if name in r.headers
        ] == []
        assert r.headers["etag"] == etag
        assert r.headers["vary"] == vary
        assert r.headers.get("last-modified") == answer.headers.get("last-modified")
        assert r.headers["x-ratelimit-used"] == used
    head = c.head(url, headers={**gh_admin_h, "If-None-Match": etag})
    assert (head.status_code, head.content, head.headers["x-ratelimit-used"]) == (304, b"", used)

    unmatched = [
        {"If-None-Match": '"bogus"'},
        {"If-Modified-Since": "garbage"},
        {"If-Modified-Since": "Mon, 01 Jan 1990 00:00:00 GMT"},
    ]
    if not has_last_modified:
        unmatched.append({"If-Modified-Since": "Sat, 03 Oct 2099 00:00:00 GMT"})
    for sent in unmatched:
        r = c.get(url, headers={**gh_admin_h, **sent})
        assert (r.status_code, sent) == (200, sent)
        assert r.content == answer.content
        assert r.headers["etag"] == etag

    late = {"If-None-Match": "", "If-Modified-Since": "Sat, 03 Oct 2099 00:00:00 GMT"}
    assert c.get(url, headers={**gh_admin_h, **late}).status_code == empty_none_match

    # The gzip measurement in backlot.main.report_github_validators: the same
    # validator weakly; a weak conditional request gets the strong tag on its 304.
    answered, expected = {}, {}
    for encoding, accepts_gzip in [
        ("gzip", True),
        ("GZip", True),
        ("gzip ; q=1", True),
        ("gzip;q=0.001", True),
        ("gzip;q=1.000", True),
        ("br, gzip;q=0.5", True),
        ("gzip, gzip;q=0", True),
        ("gzip;q=0.5, *;q=0", True),
        ("gzip;q=0", False),
        ("gzip;Q=0", False),
        ("gzip;q=0.000", False),
        ("gzip;q=0.0001", False),
        ("gzip;q=1.0001", False),
        ("gzip;q=2", False),
        ("gzip;q=abc", False),
        ("gzip;level=9", False),
        ("gzip;q=1;x=y", False),
        ("gzip;q=0, gzip", False),
        ("gzip;q=2, gzip", False),
        ("gzip;q=abc, gzip", False),
        ("gzip;level=9, gzip", False),
        ("gzip;q=0.0001, gzip", False),
        ("x-gzip", False),
        ("notgzip", False),
        ("*", False),
        ("*;q=0.5", False),
        ("gzip;q=0, *;q=1", False),
        ("identity", False),
        ("", False),
        (("gzip;q=0", "gzip"), False),
        (("gzip", "gzip;q=0"), True),
    ]:
        encodings = encoding if isinstance(encoding, tuple) else (encoding,)
        headers = [(k, v) for k, v in gh_admin_h.items() if k.lower() != "accept-encoding"]
        headers += [("Accept-Encoding", value) for value in encodings]
        compressed = accepts_gzip and "contents/" not in rest
        with c.stream("GET", url, headers=headers) as r:
            wire = b"".join(r.iter_raw())
            decoded = gzip.decompress(wire) if r.headers.get("content-encoding") == "gzip" else wire
            answered[encoding] = (
                r.status_code,
                r.headers.get("content-encoding"),
                r.headers["etag"],
                r.headers.get("content-length"),
                decoded == answer.content,
                r.headers["vary"],
                r.headers.get("last-modified"),
                r.headers.get("link"),
            )
            expected[encoding] = (
                200,
                "gzip" if compressed else None,
                f"W/{etag}" if compressed else etag,
                None if compressed else answer.headers["content-length"],
                True,
                vary,
                answer.headers.get("last-modified"),
                answer.headers.get("link"),
            )
        head = c.head(url, headers=headers)
        answered[(encoding, "head")] = (
            head.status_code,
            head.headers.get("content-encoding"),
            head.headers["etag"],
            head.headers.get("content-length"),
            head.content,
        )
        expected[(encoding, "head")] = (*expected[encoding][:4], b"")
        conditional = [*headers, ("If-None-Match", f"W/{etag}")]
        cached = c.get(url, headers=conditional)
        answered[(encoding, "cached")] = (
            cached.status_code,
            cached.content,
            cached.headers["etag"],
            cached.headers.get("content-encoding"),
            cached.headers.get("content-length"),
        )
        expected[(encoding, "cached")] = (304, b"", etag, None, None)
    assert answered == expected


def test_github_21_more_routes_carry_an_etag_and_a_matching_if_none_match_is_an_empty_304(
    gh_client, gh_admin_h, gh_org
):
    """The measurement of 21 more routes `backlot.routers.github.validators` and
    `is_not_modified` record, a row per route: the hex length of the strong `etag` of the 200,
    whether a `last-modified` is on it, its `vary`, whether `Accept-Encoding: gzip` gzips it,
    whether `W/` and the tag match it, and what an empty `If-None-Match` beside an
    `If-Modified-Since` of 2099 draws. An `If-None-Match` of `*` or of the answer's own `etag` is
    an empty 304 that keeps the `etag` and the `last-modified`, and a tag the answer does not
    carry draws the 200. A directory listing's `etag` is the tree `sha` of the commit."""
    c, _ = gh_client
    h = {**gh_admin_h, "Accept-Encoding": "identity"}
    repo = f"/github/repos/{gh_org}"
    pull = c.get(f"{repo}/gateway/pulls?state=all", headers=h).json()[0]
    number, head = pull["number"], pull["head"]["sha"]
    comment = c.get(f"{repo}/gateway/issues/{number}/comments", headers=h).json()[0]["id"]
    blob = next(
        e["sha"]
        for e in c.get(f"{repo}/codebase/git/trees/main", headers=h).json()["tree"]
        if e["type"] == "blob"
    )
    tree = c.get(f"{repo}/codebase/commits/main", headers=h).json()["commit"]["tree"]["sha"]
    v, cv = _VALIDATED_VARY, _CONTENTS_VARY
    # The comments of this pull request and the statuses of its head are a `[]`, which real does
    # not gzip (`backlot.main.report_github_validators`).
    rows = {
        f"/github/orgs/{gh_org}": (64, True, v, True, True, 200),
        f"/github/orgs/{gh_org}/repos": (64, False, v, True, True, 200),
        "/github/user/repos": (64, False, v, True, True, 200),
        f"{repo}/gateway/issues/{number}": (64, True, v, True, True, 200),
        f"{repo}/gateway/issues/{number}/comments": (64, False, v, True, True, 200),
        f"{repo}/gateway/issues/comments/{comment}": (64, False, v, True, True, 200),
        f"{repo}/gateway/pulls?state=all": (64, False, v, True, True, 200),
        f"{repo}/gateway/pulls/{number}": (64, True, cv, False, False, 304),
        f"{repo}/gateway/pulls/{number}/reviews": (64, False, v, True, True, 200),
        f"{repo}/gateway/pulls/{number}/comments": (64, False, v, False, True, 200),
        f"{repo}/gateway/pulls/{number}/commits": (64, True, v, True, True, 200),
        f"{repo}/gateway/pulls/{number}/files": (64, True, v, True, True, 200),
        f"{repo}/gateway/statuses/{head}": (64, False, v, False, True, 200),
        f"{repo}/codebase/git/ref/heads/main": (64, True, v, True, True, 200),
        f"{repo}/codebase/git/trees/main": (64, True, v, True, True, 200),
        f"{repo}/codebase/contents": (40, True, cv, False, True, 304),
        f"{repo}/codebase/contents/src": (40, True, cv, False, True, 304),
        f"{repo}/codebase/git/blobs/{blob}": (64, False, v, True, True, 200),
        f"{repo}/codebase/branches": (64, False, v, True, True, 200),
        f"{repo}/codebase/branches/main": (64, False, v, True, True, 200),
        f"{repo}/codebase/commits/main": (64, True, v, True, True, 200),
        f"{repo}/codebase/readme": (40, True, v, True, True, 200),
    }
    late = {"If-None-Match": "", "If-Modified-Since": "Sat, 03 Oct 2099 00:00:00 GMT"}
    answered, expected = {}, {}
    for url, (hex_length, has_last_modified, vary, gzips, weak, late_status) in rows.items():
        answer = c.get(url, headers=h)
        etag = answer.headers.get("etag", "")
        last_modified = answer.headers.get("last-modified")
        answered[url] = (
            answer.status_code,
            re.fullmatch(f'"[0-9a-f]{{{hex_length}}}"', etag) is not None,
            last_modified is not None,
            answer.headers.get("vary"),
            c.get(url, headers=h).headers.get("etag"),
        )
        expected[url] = (200, True, has_last_modified, vary, etag)
        r = c.get(url, headers={**h, "Accept-Encoding": "gzip"})
        answered[(url, "gzip")] = (r.headers.get("content-encoding"), r.headers.get("etag"))
        expected[(url, "gzip")] = ("gzip", f"W/{etag}") if gzips else (None, etag)
        for sent in ("*", etag, f"W/{etag}"):
            r = c.get(url, headers={**h, "If-None-Match": sent})
            answered[(url, sent)] = (
                r.status_code,
                r.content,
                r.headers.get("etag"),
                r.headers.get("last-modified"),
                "content-type" in r.headers,
            )
            matched = sent != f"W/{etag}" or weak
            expected[(url, sent)] = (
                (304, b"", etag, last_modified, False)
                if matched
                else (200, answer.content, etag, last_modified, True)
            )
        r = c.get(url, headers={**h, "If-None-Match": '"bogus"'})
        answered[(url, "bogus")] = (r.status_code, r.content == answer.content)
        expected[(url, "bogus")] = (200, True)
        answered[(url, "late")] = c.get(url, headers={**h, **late}).status_code
        expected[(url, "late")] = late_status
    for path in ("contents", "contents/src"):
        answered[path] = c.get(f"{repo}/codebase/{path}", headers=h).headers["etag"]
        expected[path] = f'"{tree}"'
    assert answered == expected


def test_github_a_conditional_request_on_a_404_and_a_401_is_answered_as_without_it(
    gh_client, gh_admin_h, gh_org
):
    """A 404 and an unauthenticated 401 carry no validators and are not turned into a 304."""
    c, _ = gh_client
    answered, expected = {}, {}
    for rest, headers, status in [
        ("no-such-repo", gh_admin_h, 404),
        ("codebase", {}, 401),
    ]:
        for condition in ({}, {"If-None-Match": "*"}):
            r = c.get(
                f"/github/repos/{gh_org}/{rest}",
                headers={**headers, "Accept-Encoding": "gzip", **condition},
            )
            key = (rest, bool(condition))
            answered[key] = (r.status_code, r.headers.get("etag"))
            expected[key] = (status, None)
    assert answered == expected


def test_github_files_do_not_take_places_under_the_listing_and_search_reads(tmp_path):
    """The issue list, the pull list and `/search/issues` with qualifiers alone answer an issue and
    a pull that 10,001 files of their repository come ahead of. A file is a row of `github_items`
    too, numbered from 1 to 90,000 (`synth.GITHUB_NUMBER_RANGE`), and the rows are read in the order
    of their numbers, so an issue numbered 100,001 comes after every file.
    """
    common = {
        "source_type": "github",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "created": "2026-01-01T00:00:00Z",
        "content": "needle",
        "repo": "big",
    }
    rows = [
        {
            **common,
            "doc_id": f"f{i}",
            "subtype": "file",
            "path": f"src/f{i}.py",
            "title": f"src/f{i}.py",
        }
        for i in range(10_001)
    ] + [
        {
            **common,
            "doc_id": "late-issue",
            "subtype": "issue",
            "number": 100_001,
            "title": "late issue",
            "state": "open",
        },
        {
            **common,
            "doc_id": "late-pull",
            "subtype": "pull_request",
            "number": 100_002,
            "title": "late pull",
            "state": "open",
        },
    ]
    settings = build_corpus(tmp_path, rows, name="files.jsonl")
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        org = c.get("/_meta/users").json()["org"]
        base = f"/github/repos/{org}/big"
        issues = c.get(f"{base}/issues", headers=h).json()
        assert sorted(i["number"] for i in issues) == [100_001, 100_002]
        pulls = c.get(f"{base}/pulls", headers=h).json()
        assert sorted(p["number"] for p in pulls) == [100_002]
        for q in (f"repo:{org}/big is:issue", f"repo:{org}/big is:pr", "is:issue"):
            found = c.get("/github/search/issues", headers=h, params={"q": q}).json()
            assert found["total_count"] == 1, q
