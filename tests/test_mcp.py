"""ACL enforced end-to-end through real MCP servers pointed at Backlot.

Uses the ``live_server`` fixture (a real ``uvicorn`` on the conftest SAMPLE corpus) and drives a
real MCP server against it: a document the admin can read is blocked for an ACL-restricted user —
same tool, same object, different identity.

- **Atlassian** (`mcp-atlassian`, Docker) — skipped unless ``docker`` runs Linux containers here,
  and failed in its place where ``BACKLOT_TEST_REQUIRE_DOCKER`` is ``1``
  (``_require_linux_docker``).
- **Notion** (`@notionhq/notion-mcp-server`, npx) — skipped unless ``npx`` (Node) is on PATH; the
  first run downloads the npm package.
- **S3** (`awslabs.aws-api-mcp-server`, uvx) — skipped unless ``uvx`` is on PATH; the first run
  downloads the package. This one isn't an ACL test (it's a broad AWS-CLI wrapper, not read-one-
  object-at-a-time like the others): it just proves the server, pointed at Backlot via
  ``AWS_ENDPOINT_URL``, lists a bucket's objects through a real signed AWS CLI call.

The other seven sources reach MCP through Backlot's own bridge, ``backlot.mcp`` — the code behind
``backlot mcp`` — which is app code and so imported and driven in-process here, one source at a
time. The stdio tests at the end run the command itself.

All require the ``mcp`` package. The vendor-server params below intentionally **duplicate** the
wiring in the per-service example files (``examples/using-mcp-with-agents/{atlassian,notion,s3}.py``)
rather than importing them — a test must not reach into ``examples/`` (no ``sys.path`` hacks); a
little copied setup is the lesser evil.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import dataclasses
import http.server
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from importlib import metadata

import pytest
import yaml

pytest.importorskip("mcp")

from backlot import mcp as backlot_mcp  # noqa: E402
from backlot import store, synth  # noqa: E402
from backlot.acl import Acl  # noqa: E402
from tests._helpers import (  # noqa: E402
    POSIX_SIGNALS,
    python_child_env,
    read_within,
    readline_within,
)


def _why_docker_runs_no_linux_containers() -> str | None:
    """Why ``docker`` cannot run Linux containers here, or None where it can. The index of
    ``ghcr.io/sooperset/mcp-atlassian:latest`` lists ``linux/amd64`` and ``linux/arm64`` images only
    (fetched 2026-10-20), and Docker on ``windows-latest`` answers but runs Windows containers, so
    the pull there finds no image and the server never starts. Podman 6.1.4 called as ``docker``
    has no ``.OSType``, exits 125 on that template and names the OS at ``.Host.OS`` instead.

    The reason names what ``docker info`` did, or that there was no ``docker`` to ask, since a CI
    job keeps no other record of it.
    """
    if not shutil.which("docker"):
        return "no `docker` on PATH"
    exits = []
    for template in ("{{.OSType}}", "{{.Host.OS}}"):
        try:
            info = subprocess.run(
                ["docker", "info", "--format", template],
                capture_output=True,
                encoding="utf-8",
                timeout=10,
            )
        except Exception as exc:  # noqa: BLE001
            return "`docker info` " + "; ".join([*exits, f"raised {type(exc).__name__}: {exc}"])
        if info.returncode == 0:
            break
        first = next(iter(info.stderr.strip().splitlines()), "nothing on stderr")
        exits.append(f"exited {info.returncode} on `{template}`: {first}")
    else:
        return "`docker info` " + "; ".join(exits)
    os_name = info.stdout.strip()
    return None if os_name == "linux" else f"`docker info` names {os_name!r} as its OS"


def _require_linux_docker() -> None:
    """Skip the calling test where ``docker`` runs no Linux containers, naming why, or fail it with
    that reason where ``BACKLOT_TEST_REQUIRE_DOCKER`` is ``1``; any other value, ``0`` among them,
    leaves the skip."""
    why = _why_docker_runs_no_linux_containers()
    if why is None:
        return
    why = f"mcp-atlassian needs Docker's Linux containers: {why}"
    if os.environ.get("BACKLOT_TEST_REQUIRE_DOCKER") == "1":
        pytest.fail(f"BACKLOT_TEST_REQUIRE_DOCKER is 1, and {why}")
    pytest.skip(why)


def _atlassian_params(base: str, token: str, username: str = "svc@example.com"):
    """`docker run` args pointing mcp-atlassian at a local server (see examples/.../atlassian.py).

    mcp-atlassian only classifies a host as Atlassian *Cloud* when it ends in `.atlassian.net`, so
    use a fake `backlot.atlassian.net` mapped to the host via `--add-host`, and Basic auth where the
    api_token is a Backlot token (Backlot resolves it to a user and enforces that user's ACL).

    ``username`` has to be that token's own address, as the real service requires — the default
    placeholder works only for the admin token, which has no address to match."""
    from mcp import StdioServerParameters

    port = base.rsplit(":", 1)[1]  # Docker reaches Backlot on the host via host-gateway
    host, url = "backlot.atlassian.net", f"http://backlot.atlassian.net:{port}"
    return StdioServerParameters(
        command="docker",
        args=[
            "run",
            "-i",
            "--rm",
            f"--add-host={host}:host-gateway",
            "-e",
            f"JIRA_URL={url}/atlassian",
            "-e",
            f"JIRA_USERNAME={username}",
            "-e",
            f"JIRA_API_TOKEN={token}",
            "-e",
            f"CONFLUENCE_URL={url}/atlassian/wiki",
            "-e",
            f"CONFLUENCE_USERNAME={username}",
            "-e",
            f"CONFLUENCE_API_TOKEN={token}",
            "-e",
            "MCP_ALLOWED_URL_DOMAINS=atlassian.net",
            "-e",
            "READ_ONLY_MODE=true",
            "ghcr.io/sooperset/mcp-atlassian:latest",
            "--transport",
            "stdio",
        ],
        # `_why_docker_runs_no_linux_containers` asked the daemon this environment names; mcp
        # 2.3.0's `stdio_client` would otherwise hand `docker run` a fixed list of variables,
        # DOCKER_HOST and DOCKER_CONTEXT not among them.
        env=dict(os.environ),
    )


def _notion_params(base: str, token: str):
    """`npx` args pointing the official notion-mcp-server at Backlot via BASE_URL."""
    from mcp import StdioServerParameters

    return StdioServerParameters(
        command="npx",
        args=["-y", "@notionhq/notion-mcp-server"],
        env={
            "BASE_URL": f"{base.rstrip('/')}/notion",
            "NOTION_TOKEN": token,
            "NOTION_VERSION": "2025-09-03",
        },
    )


def _restricted_doc(settings, user_token: str, source: str, where: str | None = None):
    """A doc of ``source`` the admin can read but this user cannot (per Backlot's own ACL)."""
    conn = store.connect_ro(settings.db_path)
    acl = Acl.load(settings.tokens_path, settings.admin_token, settings.org_name)
    caller = acl.resolve(user_token)
    vids = acl.visible_ids(conn, caller)
    for row in conn.execute(f"SELECT * FROM {store.table(source)} WHERE {where or '1=1'}"):
        key = tuple(row[c] for c in store.id_columns(source))
        if store.get_document(conn, source, *key, visible_ids=vids) is None:
            return row, caller.email
    return None, caller.email


async def _call(params, tool_pred, args, ok_pred) -> bool:
    """Connect via ``params``, call the tool matched by ``tool_pred`` with ``args``, and return
    ``ok_pred(text)`` over the response text."""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as sess:
            await sess.initialize()
            tools = (await sess.list_tools()).tools
            tool = next(t for t in tools if tool_pred(t.name))
            res = await sess.call_tool(tool.name, args)
            text = "".join(getattr(c, "text", "") for c in res.content)
            return ok_pred(text)


# --------------------------------------------------------------------------- Atlassian


# What `docker info` wrote to stderr with no daemon (Docker 29.7.2 on macOS, 2026-10-22):
# `_NO_DAEMON` on each template, exiting 1, and `_NO_HOST_FIELD` after it on `{{.Host.OS}}`.
_NO_DAEMON = (
    "failed to connect to the docker API at unix:///var/run/docker.sock; check if the path is"
    " correct and if the daemon is running: dial unix /var/run/docker.sock: connect: no such file"
    " or directory"
)
_NO_HOST_FIELD = (
    'template: :1:7: executing "" at <.Host.OS>: can\'t evaluate field Host in type'
    " system.dockerInfo\n"
)


_NO_DAEMON_ANSWERS = [(1, "\n", _NO_DAEMON + "\n"), (1, "\n", _NO_DAEMON + "\n" + _NO_HOST_FIELD)]
_NO_DAEMON_WHY = (
    f"`docker info` exited 1 on `{{{{.OSType}}}}`: {_NO_DAEMON}; exited 1 on"
    f" `{{{{.Host.OS}}}}`: {_NO_DAEMON}"
)


@pytest.mark.parametrize(
    ("docker", "answers", "required", "why"),
    [
        pytest.param(None, [], None, "no `docker` on PATH", id="no-docker"),
        pytest.param("docker", [(0, "linux\n", "")], None, None, id="linux-containers"),
        pytest.param("docker", [(0, "linux\n", "")], "1", None, id="linux-containers-required-1"),
        pytest.param(
            "docker",
            [(0, "windows\n", "")],
            None,
            "`docker info` names 'windows' as its OS",
            id="windows-containers",
        ),
        pytest.param("docker", _NO_DAEMON_ANSWERS, None, _NO_DAEMON_WHY, id="no-daemon"),
        pytest.param(
            "docker", _NO_DAEMON_ANSWERS, "", _NO_DAEMON_WHY, id="no-daemon-required-empty"
        ),
        pytest.param("docker", _NO_DAEMON_ANSWERS, "0", _NO_DAEMON_WHY, id="no-daemon-required-0"),
        pytest.param("docker", _NO_DAEMON_ANSWERS, "1", _NO_DAEMON_WHY, id="no-daemon-required-1"),
        pytest.param(
            "docker",
            [(1, "", "\n"), (2, "", "")],
            None,
            "`docker info` exited 1 on `{{.OSType}}`: nothing on stderr; exited 2 on"
            " `{{.Host.OS}}`: nothing on stderr",
            id="no-daemon-silent",
        ),
        pytest.param("docker", [(125, "", ""), (0, "linux\n", "")], None, None, id="podman"),
        pytest.param(
            "docker",
            [subprocess.TimeoutExpired],
            None,
            "`docker info` raised TimeoutExpired: Command '['docker', 'info', '--format',"
            " '{{.OSType}}']' timed out after 10 seconds",
            id="timeout",
        ),
        pytest.param(
            "docker",
            [(125, "", ""), subprocess.TimeoutExpired],
            None,
            "`docker info` exited 125 on `{{.OSType}}`: nothing on stderr; raised TimeoutExpired:"
            " Command '['docker', 'info', '--format', '{{.Host.OS}}']' timed out after 10 seconds",
            id="exit-then-timeout",
        ),
        pytest.param(
            "docker",
            [OSError(8, "Exec format error", "docker")],
            None,
            "`docker info` raised OSError: [Errno 8] Exec format error: 'docker'",
            id="not-executable",
        ),
    ],
)
def test_the_atlassian_test_runs_only_where_docker_runs_linux_containers(
    monkeypatch, docker, answers, required, why
):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        answer = answers[len(calls) - 1]
        if answer is subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(args, answer[0], stdout=answer[1], stderr=answer[2])

    monkeypatch.setattr(shutil, "which", lambda name: docker)
    monkeypatch.setattr(subprocess, "run", run)
    if required is None:
        monkeypatch.delenv("BACKLOT_TEST_REQUIRE_DOCKER", raising=False)
    else:
        monkeypatch.setenv("BACKLOT_TEST_REQUIRE_DOCKER", required)
    if why is None:
        _require_linux_docker()
    else:
        outcome = pytest.fail.Exception if required == "1" else pytest.skip.Exception
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception)) as raised:
            _require_linux_docker()
        assert type(raised.value) is outcome
        prefix = "BACKLOT_TEST_REQUIRE_DOCKER is 1, and " if required == "1" else ""
        assert raised.value.msg == f"{prefix}mcp-atlassian needs Docker's Linux containers: {why}"
    asked = [["docker", "info", "--format", t] for t in ("{{.OSType}}", "{{.Host.OS}}")]
    assert calls == asked[: len(answers)]


def test_ci_requires_docker_for_the_atlassian_test_on_linux_alone():
    """The wait step and the variable, for the reasons the comments in `ci.yml` give, and neither in
    `windows.yml`, whose Docker runs Windows containers."""
    workflows = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"
    ci = yaml.safe_load((workflows / "ci.yml").read_text(encoding="utf-8"))
    test = ci["jobs"]["test"]
    from_matrix = re.fullmatch(r"\$\{\{ *matrix\.([\w-]+) *\}\}", test["runs-on"])
    images = test["strategy"]["matrix"][from_matrix[1]] if from_matrix else [test["runs-on"]]
    assert all(image.startswith("ubuntu-") for image in images), images
    names = [s.get("name") for s in test["steps"]]
    assert names.index("Wait for the Docker daemon") < names.index("Unit tests")
    assert test["steps"][names.index("Unit tests")]["env"]["BACKLOT_TEST_REQUIRE_DOCKER"] == "1"
    windows = (workflows / "windows.yml").read_text(encoding="utf-8")
    assert "BACKLOT_TEST_REQUIRE_DOCKER" not in windows
    assert "Wait for the Docker daemon" not in windows


@pytest.mark.parametrize("name", ["DOCKER_HOST", "DOCKER_CONTEXT"])
def test_docker_run_keeps_the_variables_that_pick_its_daemon(monkeypatch, name):
    monkeypatch.setenv(name, "elsewhere")
    assert _atlassian_params("http://127.0.0.1:1", "token").env[name] == "elsewhere"


def test_mcp_atlassian_acl_enforced(live_server):
    """A Jira issue the admin reads through mcp-atlassian is not-found for a scoped user.

    Both calls carry a credential the real service would accept — the placeholder username for the
    admin, who has no address, and the user's own address for the user — so the scoped miss is the
    ACL's. Without the matching username the read would fail on auth instead, which reaches this
    test the same way and would leave it green with the ACL doing nothing; the third read is the
    control that rules that out."""
    _require_linux_docker()
    base, settings = live_server
    user = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["users"][0]
    row, email = _restricted_doc(settings, user["token"], "jira")
    assert row is not None, f"no Jira issue is ACL-restricted from {email} in the sample corpus"
    key = row["key"]  # the stored column: jira is probed, so a re-derived hash can disagree
    seen, _ = _visible_doc(settings, user["token"], "jira")
    assert seen is not None, f"no Jira issue is readable by {email} in the sample corpus"
    visible = seen["key"]

    def reads(token, username, issue_key):
        return _call(
            _atlassian_params(base, token, username),
            tool_pred=lambda n: n == "jira_get_issue",
            args={"issue_key": issue_key},
            ok_pred=lambda t: t.strip().startswith("{") and '"key"' in t,
        )

    async def all_three():
        return await asyncio.gather(
            reads(settings.admin_token, "svc@example.com", key),
            reads(user["token"], email, visible),
            reads(user["token"], email, key),
        )

    admin_read, own_read, restricted_read = asyncio.run(all_three())
    assert admin_read, "admin should read the issue through mcp-atlassian"
    assert own_read, (
        f"{email} should read an issue they can see, or the miss below is an auth failure"
    )
    assert not restricted_read, (
        f"{email} should be blocked from the restricted issue via mcp-atlassian"
    )


# --------------------------------------------------------------------------- Notion


@pytest.mark.skipif(shutil.which("npx") is None, reason="npx (Node) not available")
def test_mcp_notion_acl_enforced(live_server):
    base, settings = live_server
    user = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["users"][0]
    row, email = _restricted_doc(settings, user["token"], "notion", "subtype IS NOT 'database'")
    assert row is not None, f"no Notion page is ACL-restricted from {email} in the sample corpus"
    # The row's own `id`, not a fresh `synth.notion_id(row["doc_id"])`: notion never
    # probes, so the two agree today, but a test that re-derives instead of reading the stored
    # column would stop exercising the ACL path the day that stops being true and not notice.
    page_id = row["id"]

    def reads(token):
        return asyncio.run(
            _call(
                _notion_params(base, token),
                # the proxy names tools from OpenAPI operationIds (e.g. "API-retrieve-a-page")
                tool_pred=lambda n: "retrieve-a-page" in n or ("page" in n and "retrieve" in n),
                args={"page_id": page_id},
                ok_pred=lambda t: '"object": "page"' in t or '"object":"page"' in t,
            )
        )

    assert reads(settings.admin_token), "admin should read the page through notion-mcp-server"
    assert not reads(user["token"]), (
        f"{email} should be blocked from the page via notion-mcp-server"
    )


# --------------------------------------------------------------------------- S3


def _s3_params(base: str, token: str):
    """`uvx` args pointing the awslabs aws-api MCP server at Backlot via AWS_ENDPOINT_URL (see
    examples/.../s3.py). The server shells the AWS CLI, whose boto3 client SigV4-signs each call;
    Backlot verifies the signature against the access-key/secret derived from ``token`` (the same
    pair GET /_meta/users exposes)."""
    from mcp import StdioServerParameters

    return StdioServerParameters(
        command="uvx",
        # `@latest`, so this keeps proving Backlot against the server awslabs ships today rather
        # than one we froze. The cost is that a version uvx has not got yet is downloaded here,
        # inside the window the client's `initialize` is waiting on, and that ends as
        # `McpError('Connection closed')` rather than as a slow pass. CI fetches the server in a
        # step above pytest so the download is never on this clock.
        # `--with mcp<2`: uvx resolves this server in an env of its own, and the server is still
        # on mcp v1 — it declares `mcp>=1.23.0` with no upper bound, yet imports
        # `mcp.shared.exceptions.McpError`, which v2 renamed to `MCPError`. What used to hold that
        # resolve on v1 was the server's own `fastmcp>=3.4.3`, whose fastmcp-slim capped `mcp<2`;
        # fastmcp 4.0 lifted the cap, so unconstrained it now takes mcp 2.x and dies on the
        # ImportError before speaking a byte of protocol. Our own env is on v2 (see the `mcp`
        # extra) — the two never share a process, only the wire protocol, which negotiates.
        args=["--with", "mcp<2", "awslabs.aws-api-mcp-server@latest"],
        env={
            "AWS_ENDPOINT_URL": f"{base.rstrip('/')}/s3",
            "AWS_ACCESS_KEY_ID": synth.s3_access_key_id(token),
            "AWS_SECRET_ACCESS_KEY": synth.s3_secret_access_key(token),
            "AWS_REGION": "us-east-1",
            "READ_OPERATIONS_ONLY": "true",
        },
    )


@pytest.mark.skipif(shutil.which("uvx") is None, reason="uvx not installed")
def test_mcp_s3_lists_objects(live_server):
    """The awslabs aws-api MCP server, pointed at Backlot, lists objects via a signed AWS CLI call."""
    base, settings = live_server
    params = _s3_params(base, settings.admin_token)
    out = asyncio.run(
        _call(
            params,
            # the server also exposes a "suggest_aws_commands" tool; pick the one that runs a command.
            tool_pred=lambda name: name == "call_aws",
            args={
                "cli_command": f"aws s3api list-objects-v2 --bucket eng-artifacts "
                f"--endpoint-url {base}/s3"
            },
            ok_pred=lambda text: "runbooks/oncall.md" in text,
        )
    )
    assert out, "expected the SAMPLE eng-artifacts/runbooks/oncall.md key in the listing"


# ------------------------------------------------------ the OpenAPI→MCP bridge (backlot.mcp)


def _visible_doc(settings, user_token: str, source: str):
    """A doc of ``source`` this user CAN read — the mirror of :func:`_restricted_doc`.

    Returns ``(row, email)`` with ``row`` None when the corpus has none, so a caller says what is
    missing the way the restricted-doc callers do rather than raising ``StopIteration`` bare."""
    conn = store.connect_ro(settings.db_path)
    acl = Acl.load(settings.tokens_path, settings.admin_token, settings.org_name)
    caller = acl.resolve(user_token)
    vids = acl.visible_ids(conn, caller)
    for row in conn.execute(f"SELECT * FROM {store.table(source)}"):
        key = tuple(row[c] for c in store.id_columns(source))
        if store.get_document(conn, source, *key, visible_ids=vids) is not None:
            return row, caller.email
    return None, caller.email


def _bridge_call(base, source, creds, *, tool_pred, args, ok_pred) -> bool:
    """Exercise one source's bridge in-process: the same ``backlot.mcp.openapi_server`` that
    ``backlot mcp`` serves over stdio, driven through fastmcp's in-memory client. The spec it
    consumes is ``backlot.openapi``'s, unit-tested in ``tests/test_openapi.py``; what is proved
    here is the transport — the credential travels with every call, in whichever spelling the
    source authenticates with. Returns ``ok_pred`` over the tool's response text; a
    blocked/errored call is ``False``."""
    from fastmcp import Client

    async def _go():
        server = backlot_mcp.openapi_server(base, creds, source)
        async with Client(server) as c:
            tool = next(t for t in (await c.list_tools()) if tool_pred(t.name))
            res = await c.call_tool(tool.name, args)
            return ok_pred("".join(getattr(bl, "text", "") for bl in res.content))

    try:
        return asyncio.run(_go())
    except Exception:  # noqa: BLE001 — a blocked read may surface as a tool error
        return False


# --- one ACL property, seven surfaces -----------------------------------------------------
# Every generic-bridge source enforces the ACL the same way: the bridge forwards the caller's
# credential, so a document the admin reads through a tool is not-found for a scoped user. The
# cases differ only in which tool, which arguments, and how the document's id is spelled.
#
# Each `args` reads the row's OWN stored id column rather than re-deriving it from the dataset id.
# For github and hubspot that is load-bearing (both are probed, so a re-derived hash can disagree
# with what the row was assigned); for the rest it keeps the test exercising the ACL path on the
# day that stops being true.

_BRIDGE_CASES = [
    pytest.param(
        "github",
        "kind IS NULL OR kind != 'file'",  # a file has no served number; it is (repo, path)
        # `get_issue`, not `get_issue_comment` — a prefix match picks whichever the bridge lists
        # first, and these arguments only fit the one that takes a `number`
        lambda n: n.startswith("get_issue") and "comment" not in n,
        # the org the CORPUS produced, which tokens.yaml records — not `settings.org_name`, still
        # the unloaded default here. The GitHub surface 404s any other owner.
        lambda row, st: {
            "owner": yaml.safe_load(st.tokens_path.read_text(encoding="utf-8"))["org"],
            "repo": row["repo"],
            "number": row["number"],
        },
        lambda t, row: '"number"' in t and '"title"' in t,
        id="github",
    ),
    pytest.param(
        "hubspot",
        None,
        lambda n: n.startswith("get_object"),
        lambda row, st: {"object_type": row["object_type"], "record_id": row["id"]},
        lambda t, row: '"properties"' in t and row["id"] in t,
        id="hubspot",
    ),
    pytest.param(
        "slack",
        None,
        lambda n: n.startswith("search_messages"),
        lambda row, st: {"query": "reorg"},  # the restricted people-confidential message
        lambda t, row: "headcount" in t,  # a word only that message carries
        id="slack-search",
    ),
    pytest.param(
        "gmail",
        None,
        lambda n: n.startswith("gmail_messages_get"),
        lambda row, st: {"user_id": "me", "msg_id": row["id"], "format": "full"},
        lambda t, row: '"payload"' in t or '"snippet"' in t,
        id="gmail",
    ),
    pytest.param(
        "gdrive",
        None,
        lambda n: n.startswith("drive_files_get"),
        lambda row, st: {"file_id": row["id"]},
        lambda t, row: '"name"' in t and '"mimeType"' in t,
        id="google_drive",
    ),
    pytest.param(
        "notion",
        "subtype IS NOT 'database'",
        lambda n: n.startswith("get_page"),
        # Notion refuses a request that carries no version, so every notion tool takes one -- the
        # bridge's client sends the credential and nothing else, which
        # `test_auth_header_spells_each_source_the_way_its_client_speaks` pins.
        lambda row, st: {"page_id": row["id"], "Notion-Version": "2025-09-03"},
        lambda t, row: '"object": "page"' in t or '"object":"page"' in t,
        id="notion",
    ),
    pytest.param(
        "atlassian",
        None,
        lambda n: n.startswith("jira_get_issue"),
        lambda row, st: {"key": row["key"]},
        lambda t, row: '"key"' in t and '"fields"' in t,
        # nothing to pass: Basic for the resolved user, Bearer for the admin, both run below
        id="atlassian",
    ),
    pytest.param(
        "s3",
        None,
        lambda n: n.startswith("object_get"),
        lambda row, st: {"bucket": row["bucket"], "key": row["key"]},
        # the object's own body, which S3 returns verbatim rather than in an envelope
        lambda t, row: row["content"][:40] in t,
        id="s3",
    ),
]


@pytest.mark.parametrize("source, where, tool_pred, build_args, ok", _BRIDGE_CASES)
def test_mcp_bridge_enforces_the_acl(live_server, source, where, tool_pred, build_args, ok):
    """A document the admin reads through the bridge's own tool is not-found for a scoped user.

    The credentials come from ``backlot.mcp.resolve``, the same email-to-credentials step
    ``backlot mcp --user`` runs, so what is exercised is the resolution as well as the transport —
    including S3, whose calls are signed rather than bearer-authenticated."""
    pytest.importorskip("fastmcp")
    base, settings = live_server
    user = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["users"][0]
    doc_source = {"gdrive": "google_drive", "atlassian": "jira"}.get(source, source)
    row, email = _restricted_doc(settings, user["token"], doc_source, where)
    assert row is not None, f"no {doc_source} document is ACL-restricted from {email} in SAMPLE"
    args = build_args(row, settings)

    def reads(creds):
        return _bridge_call(
            base, source, creds, tool_pred=tool_pred, args=args, ok_pred=lambda t: ok(t, row)
        )

    assert reads(backlot_mcp.resolve(base, None)), f"admin should read the {doc_source} document"
    assert not reads(backlot_mcp.resolve(base, email)), (
        f"{email} should be blocked from the {doc_source} document"
    )


def test_auth_header_spells_each_source_the_way_its_client_speaks():
    """Which scheme goes on the wire, asserted on the header rather than on an answer: Backlot's
    Atlassian surface takes Bearer too (``auth.atlassian_caller``), so a credential that resolves
    reads the same either way and no round-trip can tell the two apart. One that does NOT resolve
    is now separable — a failed pair is served anonymously where a failed bearer is a 403 — but
    that says which credential failed, not which scheme a working one was sent under. The reason
    the Basic branch exists is mcp-atlassian, which speaks ``email:api_token`` and nothing else,
    so that is what has to be pinned."""
    creds = backlot_mcp.Credentials(
        token="usr-abc", email="ava@acme.com", s3_access_key_id="AKIA", s3_secret_access_key="s"
    )
    header = backlot_mcp._auth_header(creds, "atlassian")["Authorization"]
    scheme, _, payload = header.partition(" ")
    assert scheme == "Basic"
    assert base64.b64decode(payload).decode() == "ava@acme.com:usr-abc"
    for source in ("slack", "github", "notion", "fireflies"):
        assert backlot_mcp._auth_header(creds, source) == {"Authorization": "Bearer usr-abc"}
    # no scheme for Linear, which refuses a key under Bearer
    assert backlot_mcp._auth_header(creds, "linear") == {"Authorization": "usr-abc"}
    # the admin has no email to put in a username, so Atlassian falls back to Bearer for them
    admin = dataclasses.replace(creds, email=None)
    assert backlot_mcp._auth_header(admin, "atlassian") == {"Authorization": "Bearer usr-abc"}


def test_mcp_atlassian_bridge_authenticates_basic_for_the_resolved_user(live_server):
    """The Atlassian case above only asserts a scoped user is BLOCKED from a restricted issue, and
    `_bridge_call` reports a rejected credential the same way it reports a hidden document, so on
    its own it stays green with the Basic header corrupted. This is the positive half, and now that
    ``auth.resolve_basic`` requires the pair it shows both halves authenticated: neither the
    address nor the token reads anything alone.

    Which half sits where is asserted on the header in
    ``test_auth_header_spells_each_source_the_way_its_client_speaks``, which catches a swap without
    a round trip — Backlot's Atlassian surface takes Bearer too, so no answer can tell the schemes
    apart."""
    pytest.importorskip("fastmcp")
    base, settings = live_server
    email = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["users"][0]["email"]
    creds = backlot_mcp.resolve(base, email)
    row, _ = _visible_doc(settings, creds.token, "jira")
    assert row is not None, f"no Jira issue is readable by {email} in the sample corpus"
    assert _bridge_call(
        base,
        "atlassian",
        creds,
        tool_pred=lambda n: n.startswith("jira_get_issue"),
        args={"key": row["key"]},
        ok_pred=lambda t: row["key"] in t and '"fields"' in t,
    ), f"Basic {email}:<token> should read an issue that user can see"


def test_mcp_s3_bridge_signs_for_the_resolved_user(live_server):
    """The S3 case above asserts a scoped user CANNOT read a restricted object, and `_bridge_call`
    reports a refused signature the same way it reports a hidden object — so on its own that
    assertion would stay green if per-user key derivation broke. This is the other half: the same
    user's own keys sign a readable object successfully, so the refusal above is the ACL's."""
    pytest.importorskip("fastmcp")
    base, settings = live_server
    email = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["users"][0]["email"]
    creds = backlot_mcp.resolve(base, email)
    conn = store.connect_ro(settings.db_path)
    acl = Acl.load(settings.tokens_path, settings.admin_token, settings.org_name)
    vids = acl.visible_ids(conn, acl.resolve(creds.token))
    row = next(
        r
        for r in conn.execute("SELECT * FROM s3_objects")
        if store.get_document(conn, "s3", r["bucket"], r["key"], visible_ids=vids) is not None
    )
    assert _bridge_call(
        base,
        "s3",
        creds,
        tool_pred=lambda n: n.startswith("object_get"),
        args={"bucket": row["bucket"], "key": row["key"]},
        ok_pred=lambda t: row["content"][:40] in t,
    ), f"{email}'s own access keys should sign a readable object"


# ------------------------------------------ Linear + Fireflies (GraphQL→MCP bridge)
# The other two sources are GraphQL-only, so there is no OpenAPI operation to slice and the
# bridge derives its tools from introspection instead (`backlot.graphql.mcp_tools`, unit-tested
# in tests/test_graphql.py, with the per-vendor documents checked in test_linear.py /
# test_fireflies.py). What is left to prove here is the same property the REST bridges prove:
# the tool carries the caller's credential, so Backlot's ACL decides what comes back.


def _graphql_bridge_call(base, source, creds, *, tool_name, args, ok_pred, depth) -> bool:
    """Exercise one GraphQL source's bridge in-process: ``backlot.mcp.graphql_server``, the same
    server ``backlot mcp`` runs over stdio, driven through fastmcp's in-memory client. The
    derivation it serves is unit-tested in ``tests/test_graphql.py``; what is proved here is that
    the tool posts its document with the caller's credential, and that the server reports Backlot's
    version and icons in ``serverInfo``. Returns ``ok_pred`` over the tool's response text."""
    from fastmcp import Client

    async def _go():
        server = backlot_mcp.graphql_server(base, creds, source, depth=depth)
        async with Client(server) as c:
            version = c.server_info.version
            assert _icons(c.server_info) == list(backlot_mcp.ICONS)
            try:
                res = await c.call_tool(tool_name, args)
            except Exception:  # noqa: BLE001 — a blocked read may surface as a tool error
                return version, False
            return version, ok_pred("".join(getattr(b, "text", "") for b in res.content))

    version, ok = asyncio.run(_go())
    assert version == metadata.version("backlot")
    return ok


@pytest.mark.parametrize(
    "source, tool_name, depth",
    [
        # depth 1 for linear and the default 2 for fireflies, which is what the launchers pass.
        pytest.param("linear", "issue", 1, id="linear"),
        pytest.param("fireflies", "transcript", 2, id="fireflies"),
    ],
)
def test_mcp_graphql_bridge_enforces_the_acl(live_server, source, tool_name, depth):
    """A transcript or issue the admin reads through the derived tool is unreadable for a
    scoped user — a field error for Linear's non-null `Issue!`, a null for Fireflies."""
    pytest.importorskip("fastmcp")
    base, settings = live_server
    user = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["users"][0]
    row, email = _restricted_doc(settings, user["token"], source)
    assert row is not None, f"no {source} document is ACL-restricted from {email} in SAMPLE"

    def reads(creds):
        return _graphql_bridge_call(
            base,
            source,
            creds,
            tool_name=tool_name,
            args={"id": row["id"]},
            ok_pred=lambda t: row["title"] in t,
            depth=depth,
        )

    assert reads(backlot_mcp.resolve(base, None)), f"admin should read the {source} document"
    assert not reads(backlot_mcp.resolve(base, email)), (
        f"{email} should be blocked from the {source} document"
    )


def test_mcp_graphql_bridge_round_trips_a_nested_filter(live_server):
    """The payoff of expanding input objects into the tool's JSON Schema: `IssueFilter` reaches
    the endpoint as a variable and narrows the result, and `pageInfo` comes back so the caller
    can tell whether more remains."""
    pytest.importorskip("fastmcp")
    base, settings = live_server
    row = next(
        iter(
            store.connect_ro(settings.db_path).execute(
                "SELECT title FROM linear_issues ORDER BY id LIMIT 1"
            )
        )
    )
    word = max(row["title"].split(), key=len)

    def ok(text):
        body = json.loads(text)["data"]["issues"]
        titles = [n["title"] for n in body["nodes"]]
        # every row matched, not merely some rows returned — an ignored filter would pass that
        return (
            bool(titles)
            and all(word.lower() in t.lower() for t in titles)
            and "hasNextPage" in body["pageInfo"]
        )

    assert _graphql_bridge_call(
        base,
        "linear",
        backlot_mcp.resolve(base, None),
        tool_name="issues",
        args={"filter": {"title": {"containsIgnoreCase": word}}, "first": 5},
        ok_pred=ok,
        depth=1,
    )


def _drive_file(settings, title: str) -> str:
    conn = store.connect_ro(settings.db_path)
    return conn.execute(
        f"SELECT id FROM {store.table('google_drive')} WHERE title = ?", [title]
    ).fetchone()["id"]


@pytest.mark.parametrize(
    "source, user, tool, build_args, ok",
    [
        pytest.param(
            "hubspot",
            None,
            "search_objects",
            lambda st: {
                "object_type": "companies",
                "filterGroups": [
                    {
                        "filters": [
                            {"propertyName": "industry", "operator": "EQ", "value": "healthcare"}
                        ]
                    }
                ],
            },
            lambda t: '"total"' in t and "Acme Health" in t,
            id="hubspot-search",
        ),
        pytest.param(
            "gdrive",
            None,
            "docs_create",
            lambda st: {"title": "Bridge notes"},
            lambda t: '"title": "Bridge notes"' in t or '"title":"Bridge notes"' in t,
            id="docs-create",
        ),
        pytest.param(
            "gdrive",
            None,
            "sheets_create",
            lambda st: {
                "properties": {"title": "Bridge book"},
                "sheets": [{"properties": {"title": "Pipeline"}}],
            },
            lambda t: "Bridge book" in t and "Pipeline" in t,
            id="sheets-create",
        ),
        pytest.param(
            "gdrive",
            "cfo@acme.com",
            "sheets_values_update",
            lambda st: {
                "spreadsheet_id": _drive_file(st, "Q1 Revenue Model"),
                "a1_range": "A4:B4",
                "valueInputOption": "RAW",
                "values": [["Mar", 150000]],
            },
            lambda t: '"updatedCells": 2' in t or '"updatedCells":2' in t,
            id="sheets-values-update",
        ),
        # a match for nothing, so the shared server's Doc keeps its text
        pytest.param(
            "gdrive",
            "mia@acme.com",
            "docs_batch_update",
            lambda st: {
                "document_id": _drive_file(st, "Brand guidelines v3"),
                "requests": [
                    {
                        "replaceAllText": {
                            "containsText": {"text": "no such text"},
                            "replaceText": "x",
                        }
                    }
                ],
            },
            lambda t: '"replaceAllText"' in t,
            id="docs-batch-update",
        ),
    ],
)
def test_mcp_bridge_sends_a_tools_request_body(live_server, source, user, tool, build_args, ok):
    """A request body reaches the route through the bridge's tool: the fields of the body the
    route declares are the tool's arguments, nested ones included, and what comes back shows the
    route read them."""
    pytest.importorskip("fastmcp")
    base, settings = live_server
    assert _bridge_call(
        base,
        source,
        backlot_mcp.resolve(base, user),
        tool_pred=lambda n: n == tool,
        args=build_args(settings),
        ok_pred=ok,
    )


def test_mcp_notion_tools_take_the_version_every_request_carries(live_server):
    """Notion refuses a request that sends no `Notion-Version`, so a tool that cannot send one is
    unusable: the bridge's client carries the credential and nothing else (asserted on the header
    in `test_auth_header_spells_each_source_the_way_its_client_speaks`). Every notion route
    declares the header, which is what puts it in every tool's arguments; the query pair is where
    the value also decides which of the two answers, so both are called under the version their
    path is served for."""
    pytest.importorskip("fastmcp")
    from fastmcp import Client

    base, _ = live_server
    creds = backlot_mcp.resolve(base, None)
    did, dsid = synth.notion_id("nt-tasks-db"), synth.notion_data_source_id("nt-tasks-db")

    async def _go():
        server = backlot_mcp.openapi_server(base, creds, "notion")
        async with Client(server) as c:
            tools = {t.name: t for t in await c.list_tools()}
            assert tools, "expected the notion tools"
            without = [
                n
                for n, t in tools.items()
                if "Notion-Version" not in ((t.input_schema or {}).get("required") or [])
            ]
            assert not without, without
            out = {}
            for name, args in (
                ("query_data_source", {"data_source_id": dsid, "Notion-Version": "2025-09-03"}),
                ("query_database", {"database_id": did, "Notion-Version": "2022-06-28"}),
            ):
                res = await c.call_tool(name, args)
                out[name] = "".join(getattr(b, "text", "") for b in res.content)
            return out

    answers = asyncio.run(_go())
    for name, text in answers.items():
        assert '"object": "page"' in text or '"object":"page"' in text, (name, text[:200])


# The pattern `backlot.mcp.ARGUMENT_NAME` quotes from the Anthropic API's 400, written out here so a
# change to that constant is a failure rather than a new expectation.
_ANTHROPIC_KEY = re.compile(r"[a-zA-Z0-9_.-]{1,64}")


def _graph_user(text):
    """Whether the user has ``displayName``, and ``givenName``, which only the default has."""
    user = json.loads(text)
    return "displayName" in user, "givenName" in user


def _google_not_found(text):
    """Whether the answer is the 404, and whether it has an ``errors`` list."""
    error = json.loads(text.partition(" - ")[2])["error"]
    return error["status"] == "NOT_FOUND", "errors" in error


# One call each through its source's bridge: (id, source, tool, arguments, read, is_error, answer),
# the answer being what `read` makes of the call's text. Graph's `$select` trims the user to the
# properties it names, and Gmail's 404 under `$.xgafv` set to 2 has no `errors` list
# (`backlot.errors.google.has_errors_array`). The rows of a source are next to each other, since
# the test opens one session per source.
_CALL_ROWS = [
    (
        "msteams-select",
        "msteams",
        "me",
        {"select": "displayName"},
        _graph_user,
        False,
        (True, False),
    ),
    ("msteams-default", "msteams", "me", {}, _graph_user, False, (True, True)),
    (
        "msteams-count",
        "msteams",
        "users_count",
        {"ConsistencyLevel": "eventual", "filter": "startswith(displayName,'A')"},
        json.loads,
        False,
        {"result": 1},
    ),
    (
        "gmail-xgafv",
        "gmail",
        "gmail_label_get",
        {"user_id": "me", "label_id": "no-such-label", "xgafv": "2"},
        _google_not_found,
        True,
        (True, False),
    ),
    (
        "gmail-default",
        "gmail",
        "gmail_label_get",
        {"user_id": "me", "label_id": "no-such-label"},
        _google_not_found,
        True,
        (True, True),
    ),
    ("gmail-unknown-tool", "gmail", "no_such_tool", {}, str, True, "Unknown tool: 'no_such_tool'"),
]


def test_a_call_reaches_its_route_under_the_vendors_names_or_hears_its_tool_is_unknown(
    live_server,
):
    """An argument renamed for the Anthropic API still reaches the route as the parameter the
    vendor names, and a call to a name the source has no tool by hears that the tool is unknown
    rather than an internal error. Its own function, not rows of ``_BRIDGE_CASES``, which compare
    two callers on one call."""
    pytest.importorskip("fastmcp")
    from fastmcp import Client

    base, _ = live_server
    creds = backlot_mcp.resolve(base, None)

    async def _go():
        answered = {}
        for source in dict.fromkeys(row[1] for row in _CALL_ROWS):
            async with Client(backlot_mcp.openapi_server(base, creds, source)) as c:
                for row_id, row_source, tool, arguments, read, _, _ in _CALL_ROWS:
                    if row_source == source:
                        # an error the session raises, or `read` does, is the row's answer
                        try:
                            res = await c.call_tool(tool, arguments, raise_on_error=False)
                            text = "".join(getattr(b, "text", "") for b in res.content)
                            answered[row_id] = (res.is_error, read(text))
                        except Exception as e:
                            answered[row_id] = (type(e).__name__, str(e))
        return answered

    answered = asyncio.run(_go())
    expected = {row_id: (is_error, answer) for row_id, *_, is_error, answer in _CALL_ROWS}
    assert answered == expected


# (id, properties, the arguments the tool lists for them or the error `_with_argument_names` raises)
_RENAME_ROWS = [
    (
        "select",
        {"$select": {"description": "Comma-separated properties to return."}, "user_id": {}},
        [("select", "Comma-separated properties to return. Sent as `$select`."), ("user_id", None)],
    ),
    ("xgafv", {"$.xgafv": {}}, [("xgafv", "Sent as `$.xgafv`.")]),
    ("leading-dash", {"$-x": {}}, [("x", "Sent as `$-x`.")]),
    ("unchanged", {"user_id": {}}, [("user_id", None)]),
    # a name the pattern takes keeps even a leading dot, the character a rename strips there
    ("leading-dot", {".x": {}}, [(".x", None)]),
    ("only-a-dot", {".": {}}, [(".", None)]),
    ("64-characters", {"a" * 64: {}}, [("a" * 64, None)]),
    # the length the pattern reads is the stripped name's
    ("64-once-stripped", {"$" + "a" * 64: {}}, [("a" * 64, f"Sent as `${'a' * 64}`.")]),
    (
        "65-characters",
        {"a" * 65: {}},
        f"parameter {'a' * 65!r} has no argument name the Anthropic API takes",
    ),
    ("nothing-left", {"$": {}}, "parameter '$' has no argument name the Anthropic API takes"),
    ("a-dot-left", {"$.": {}}, "parameter '$.' has no argument name the Anthropic API takes"),
    ("non-ascii", {"ééé": {}}, "parameter 'ééé' has no argument name the Anthropic API takes"),
    (
        "renamed-onto-a-name",
        {"$filter": {}, "filter": {}},
        "tool 't': parameters '$filter' and 'filter' both go by 'filter'",
    ),
    (
        "two-renamed-onto-one",
        {"$filter": {}, "$.filter": {}},
        "tool 't': parameters '$filter' and '$.filter' both go by 'filter'",
    ),
]


def test_an_argument_the_pattern_refuses_is_renamed_or_named_in_an_error():
    """Each argument the pattern refuses goes by the name :func:`backlot.mcp.argument_name` gives
    it, its description naming what the call is sent as, and each argument the pattern takes keeps
    its name. A tool with an argument no name the pattern takes can be made of, or with two that
    would go by one name, is refused with an error that names them."""
    pytest.importorskip("fastmcp")
    from fastmcp.tools import Tool

    class _Tool(Tool):
        async def run(self, arguments):
            return None

    answered = {}
    for row_id, properties, _ in _RENAME_ROWS:
        tool = _Tool(name="t", parameters={"type": "object", "properties": properties})
        try:
            listed = backlot_mcp._with_argument_names(tool).parameters["properties"]
        except ValueError as e:
            answered[row_id] = str(e)
        else:
            answered[row_id] = [(name, p.get("description")) for name, p in listed.items()]
    assert answered == {row_id: expected for row_id, _, expected in _RENAME_ROWS}


# ------------------------------------------------------------------ `backlot mcp` over stdio
# The command an MCP client runs. The in-memory tests above prove each source's bridge; these prove
# the process around it: the stdio transport, the per-source namespace, the server it starts when
# none answers, and that the person named on its command line is the one every tool call answers as.


def _mcp_params(*args, env=None):
    from mcp import StdioServerParameters

    # `-m backlot` through this interpreter, the way the examples and `backlot.server` run it.
    return StdioServerParameters(
        command=sys.executable, args=["-m", "backlot", "mcp", *args], env=env
    )


def _icons(server_info) -> list[dict]:
    """``serverInfo.icons`` in the wire spelling server.json uses."""
    return [i.model_dump(mode="json", by_alias=True, exclude_none=True) for i in server_info.icons]


async def _tools_and_instructions(params, errlog=None) -> tuple[list, str | None]:
    """The tools a session lists, and the ``instructions`` it advertised alongside them — a client
    feeds the latter to the model, so the two have to agree about which sources exist. Also asserts
    that ``initialize`` reported Backlot's version and icons."""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    async with stdio_client(params, errlog=errlog or sys.stderr) as (r, w):
        async with ClientSession(r, w) as sess:
            init = await sess.initialize()
            assert init.server_info.version == metadata.version("backlot")
            assert _icons(init.server_info) == list(backlot_mcp.ICONS)
            return (await sess.list_tools()).tools, init.instructions


async def _tool_names(params, errlog=None) -> list[str]:
    tools, _ = await _tools_and_instructions(params, errlog=errlog)
    return [t.name for t in tools]


def _served_tool_ids(base: str, source: str) -> set[str]:
    """The operationIds of one source's MCP-ready spec — by contract the tool names it yields."""
    with urllib.request.urlopen(f"{base}/_meta/openapi/{source}", timeout=10) as r:
        spec = json.load(r)
    return {
        op["operationId"]
        for item in spec["paths"].values()
        for method, op in item.items()
        if isinstance(op, dict) and "operationId" in op
    }


def test_backlot_mcp_serves_one_source_under_its_own_tool_names(live_server):
    """`--source slack` is the Slack bridge alone: every tool is one operation of the served spec,
    under the name the spec gives it, with no namespace in front."""
    base, _ = live_server
    names = asyncio.run(_tool_names(_mcp_params("--source", "slack", "--url", base)))
    assert set(names) == _served_tool_ids(base, "slack")
    assert "search_messages" in names


def test_backlot_mcp_serves_every_source_namespaced(live_server):
    """No `--source` is all of them in one server, each tool prefixed with its source so two
    vendors' same-named operations cannot collide — and none long enough for an MCP client's
    64-character cap to truncate. Nor does any tool take an argument `_ANTHROPIC_KEY` refuses."""
    base, _ = live_server
    tools, _ = asyncio.run(_tools_and_instructions(_mcp_params("--url", base)))
    names = [t.name for t in tools]
    refused = {
        t.name: bad
        for t in tools
        if (
            bad := [
                a for a in t.input_schema.get("properties", {}) if not _ANTHROPIC_KEY.fullmatch(a)
            ]
        )
    }
    assert not refused, refused
    by_source = collections.defaultdict(set)
    for name in names:
        source, _, tool = name.partition("_")
        by_source[source].add(tool)
    assert set(by_source) == set(backlot_mcp.SOURCES)
    for source in backlot_mcp.OPENAPI_SOURCES:
        expected = {
            backlot_mcp.mounted_name(source, op)[len(source) + 1 :]
            for op in _served_tool_ids(base, source)
        }
        assert by_source[source] == expected, source
    assert {"issue", "issues", "teams", "comments"} <= by_source["linear"]
    assert {"transcript", "transcripts", "user", "users"} <= by_source["fireflies"]
    assert {"list_buckets", "bucket_get", "object_get"} == by_source["s3"]
    # the Gmail and Drive handlers carry a module-local prefix; the namespace folds it in
    assert {"gmail_messages_list", "gmail_labels", "gdrive_files_list", "gdrive_about"} <= set(
        names
    )
    stutters = [n for n in names if n.split("_")[0] in n.split("_")[1:2]]
    assert not stutters, stutters
    assert max(map(len, names)) <= 64, sorted(names, key=len)[-3:]


def test_mounted_name_folds_a_handler_prefix_into_the_namespace():
    assert backlot_mcp.mounted_name("slack", "search_messages") == "slack_search_messages"
    assert backlot_mcp.mounted_name("gmail", "gmail_messages_list") == "gmail_messages_list"
    assert backlot_mcp.mounted_name("gdrive", "drive_files_list") == "gdrive_files_list"
    # a Drive-slice tool without the handler prefix is namespaced like any other
    assert backlot_mcp.mounted_name("gdrive", "docs_get") == "gdrive_docs_get"


class _Health(threading.Thread):
    """An HTTP server answering `/health` with `body` after `delay` seconds — something that is
    not Backlot, or a Backlot that is slow, depending on what the test hands it."""

    def __init__(self, body: bytes, delay: float = 0):
        super().__init__(daemon=True)
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(outer.delay)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(outer.body)

            def log_message(self, *a):  # quiet
                pass

        self.body, self.delay = body, delay
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def run(self):
        self.httpd.serve_forever()

    def stop(self):
        self.httpd.shutdown()


def test_is_backlot_wants_the_documents_key_not_just_a_200():
    """The default port is shared with every other local dev server. A 200 from a `/health` whose
    body has no `documents` is one of those, and attaching to it would send every tool call into
    404s — so a 200 alone is not enough."""
    other = _Health(b'{"status": "ok"}')
    other.start()
    try:
        assert not backlot_mcp.is_backlot(other.url)
    finally:
        other.stop()
    ours = _Health(b'{"status": "ok", "documents": null}')
    ours.start()
    try:
        assert backlot_mcp.is_backlot(ours.url)
    finally:
        ours.stop()


def test_a_named_server_gets_the_remote_budget_the_default_port_probe_does_not():
    """The 2s probe suits a speculative look at the default port. A server the caller NAMED with
    --url may be a remote hop; measured, a Backlot whose `/health` takes 3s reads as absent at the
    probe's budget and present at the named-server one — and `attach` passes the latter."""
    slow = _Health(b'{"documents": 12}', delay=3)
    slow.start()
    try:
        assert not backlot_mcp.is_backlot(slow.url)
        assert backlot_mcp.is_backlot(slow.url, timeout=backlot_mcp.NAMED_SERVER_TIMEOUT)
        with backlot_mcp.attach(slow.url) as base:
            assert base == slow.url
    finally:
        slow.stop()


def test_attach_says_when_a_data_dir_cannot_be_honoured(monkeypatch, capsys):
    """With a Backlot already on the default port, `attach` bridges it and never reaches the data
    dir. A `--data-dir` names a corpus the way `--url` names a server, so dropping it silently
    would hand the caller another corpus's answers as their own; the note on stderr says so."""
    monkeypatch.setattr(
        backlot_mcp, "is_backlot", lambda url, timeout=2: url == backlot_mcp.DEFAULT_URL
    )
    monkeypatch.setenv("BACKLOT_DATA_DIR", "/corpora/mine")
    with backlot_mcp.attach() as base:
        assert base == backlot_mcp.DEFAULT_URL
    err = capsys.readouterr().err
    assert "--data-dir is not used" in err and "/corpora/mine" in err, err
    monkeypatch.delenv("BACKLOT_DATA_DIR")
    with backlot_mcp.attach():
        pass
    assert "--data-dir" not in capsys.readouterr().err


def test_graphql_outcome_flags_a_refusal_but_not_a_field_error_beside_data():
    """Only an envelope with no `data` at all is a tool error. A field error beside partial data —
    a nullable field the ACL hid inside an otherwise-fine result — is an answer, and flagging it
    would have an agent discard a mostly-complete one."""
    refused = {"data": None, "errors": [{"message": "not found"}]}
    partial = {"data": {"issue": {"id": "1", "assignee": None}}, "errors": [{"message": "hidden"}]}
    clean = {"data": {"issue": {"id": "1"}}}
    assert backlot_mcp.graphql_outcome(refused) == (json.dumps(refused), True)
    assert backlot_mcp.graphql_outcome(partial) == (json.dumps(partial), False)
    assert backlot_mcp.graphql_outcome(clean) == (json.dumps(clean), False)


def test_openapi_bridge_passes_a_response_through_even_when_it_breaks_its_own_schema(monkeypatch):
    """`validate_output=False` is the fidelity rule: Backlot's answer is the truth, and the bridge
    never rejects it for disagreeing with a schema. Pinned with a spec that promises an integer and
    a server that answers a string — with validation on, the tool call fails instead."""
    pytest.importorskip("fastmcp")
    import httpx2
    from fastmcp import Client

    spec = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "0"},
        "paths": {
            "/thing": {
                "get": {
                    "operationId": "thing",
                    "responses": {
                        "200": {
                            "description": "one thing",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"n": {"type": "integer"}},
                                        "required": ["n"],
                                    }
                                }
                            },
                        }
                    },
                }
            }
        },
    }
    real_client = httpx2.AsyncClient

    def handler(request):
        return httpx2.Response(200, json={"n": "not-an-integer"})

    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx2.MockTransport(handler), **kw),
    )
    creds = backlot_mcp.Credentials(
        token="t", email=None, s3_access_key_id="a", s3_secret_access_key="s"
    )
    server = backlot_mcp.openapi_server("http://backlot.invalid", creds, "slack", spec=spec)

    async def _go():
        async with Client(server) as c:
            res = await c.call_tool("thing", {}, raise_on_error=False)
            return res.is_error, "".join(getattr(b, "text", "") for b in res.content)

    is_error, text = asyncio.run(_go())
    assert not is_error and "not-an-integer" in text, (is_error, text)


def test_build_server_fetches_every_source_concurrently(monkeypatch):
    """Every spec fetch is in flight at once."""
    pytest.importorskip("fastmcp")
    spec = {"openapi": "3.1.0", "info": {"title": "t", "version": "0"}, "paths": {}}
    all_fetching = threading.Barrier(len(backlot_mcp.OPENAPI_SOURCES), timeout=10)
    fetched = set()

    def overlapping_spec(base_url, source):
        fetched.add(source)
        all_fetching.wait()
        return spec

    monkeypatch.setattr(backlot_mcp, "openapi_spec", overlapping_spec)
    creds = backlot_mcp.Credentials(
        token="t", email=None, s3_access_key_id="a", s3_secret_access_key="s"
    )
    backlot_mcp.build_server("http://backlot.invalid", creds, backlot_mcp.OPENAPI_SOURCES)
    assert fetched == set(backlot_mcp.OPENAPI_SOURCES)


def _initialised_mcp(*args, env=None, timeout=120):
    """`backlot mcp` as a subprocess with stdin held OPEN, past its MCP handshake. Returns the
    process; the caller signals it. A supervisor that signals and waits holds stdin exactly so.

    When the handshake gets no result, or none within ``timeout`` seconds, the process is ended and
    the test fails with what it wrote to stderr, which ``PYTHONIOENCODING`` has it write in the
    UTF-8 it is read in. That read is bounded: the `backlot import` that `serve()` runs inherits the
    same stderr, and may still be holding it once `backlot mcp` has ended. Its stdin and stderr are
    closed then; its stdout is not, since closing it waits for the `readline_within` read that may
    still be pending on it."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "backlot", "mcp", *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**(os.environ if env is None else env), "PYTHONIOENCODING": "utf-8"},
    )
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
    proc.stdin.write((json.dumps(init) + "\n").encode())
    proc.stdin.flush()
    line = readline_within(proc.stdout, timeout)
    if line is None or b'"result"' not in line:
        proc.kill()
        proc.wait()
        got = f"no initialize response within {timeout}s" if line is None else f"got {line!r}"
        err = read_within(proc.stderr, 10).decode(errors="replace")
        proc.stdin.close()
        proc.stderr.close()
        pytest.fail(f"{got}; `backlot mcp` wrote to stderr:\n{err}")
    return proc


@pytest.mark.windows
@pytest.mark.parametrize(
    "listen, timeout, got, wrote",
    [
        pytest.param(False, 120, "got b''", ["no Backlot server answers at {url}"], id="exits"),
        pytest.param(True, 2, "no initialize response within 2s", [], id="stalls"),
    ],
)
def test_a_failed_handshake_ends_backlot_mcp_and_fails_the_test_with_its_stderr(
    monkeypatch, listen, timeout, got, wrote
):
    """A port nothing listens on makes `backlot mcp` refuse the `--url` and exit; one that listens
    and never answers holds it in its probe of that url for `NAMED_SERVER_TIMEOUT`, longer than the
    row's ``timeout``. The url ends in a fragment, which the probe does not send, holding a
    character cp1252 has none for, and the test runs under ``PYTHONIOENCODING=cp1252``, the encoding
    `serve()` notes for a redirected stream on a Western Windows: the refusal reaches the failure
    message as written only when `_initialised_mcp` sets the child's encoding. `Popen` is wrapped to
    keep the process, which `_initialised_mcp` does not return when it fails, and whose stdout is
    the test's to close."""
    started = []
    popen = subprocess.Popen

    def start(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        if listen:
            sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}#한"
        with pytest.raises(pytest.fail.Exception) as failed:
            _initialised_mcp("--source", "slack", "--url", url, timeout=timeout)
    proc = started[0]
    proc.stdout.close()
    first, err = failed.value.msg.split("\n", 1)
    assert first == f"{got}; `backlot mcp` wrote to stderr:"
    assert err.splitlines() == [line.format(url=url) for line in wrote]
    assert proc.poll() is not None
    assert proc.stdin.closed and proc.stderr.closed


# The exit code `Popen.terminate()` leaves `backlot mcp` with: 128 + SIGTERM from its handler on
# POSIX, and on Windows the 1 that `terminate()` passes to `TerminateProcess`.
_TERMINATED = 1 if sys.platform == "win32" else 128 + signal.SIGTERM


def _running(pid: int) -> bool:
    """Whether process ``pid`` is still running. On Windows `os.kill(pid, 0)` cannot ask that:
    signal 0 there is CTRL_C_EVENT, which `os.kill` sends as a console event."""
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    import ctypes
    from ctypes import wintypes

    process_query_limited_information, still_active = 0x1000, 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


@POSIX_SIGNALS
@pytest.mark.parametrize("signame", ["SIGTERM", "SIGINT", "SIGHUP"])
def test_backlot_mcp_exits_on_a_signal_with_stdin_still_open(live_server, signame):
    """A supervisor that signals its child and waits must not hang: with stdin held open, each
    terminating signal ends the process with the conventional 128+N."""
    base, _ = live_server
    sig = getattr(signal, signame)
    with _initialised_mcp("--source", "slack", "--url", base) as proc:
        try:
            proc.send_signal(sig)
            code = proc.wait(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
        assert code == 128 + sig, (code, proc.stderr.read()[-500:])


# `backlot mcp` in which a sidecar thread delivers the named signal to ITSELF with `pthread_kill`,
# once the server is up: the case a process-directed `kill` produces whenever the kernel picks a
# thread other than the main one, made deterministic. Nothing in backlot is patched.
_MCP_SIGNALLED_ON_ANOTHER_THREAD = """
import signal, sys, threading, time
import backlot.mcp as mcp

def sidecar():
    time.sleep(1.0)
    signal.pthread_kill(threading.get_ident(), getattr(signal, sys.argv[1]))
    time.sleep(60)

threading.Thread(target=sidecar, daemon=True).start()
mcp.run(["slack"], url=sys.argv[2])
"""


@POSIX_SIGNALS
@pytest.mark.parametrize("signame", ["SIGTERM", "SIGINT", "SIGHUP"])
def test_backlot_mcp_exits_when_the_signal_lands_on_another_thread(live_server, signame):
    """A Python-level handler runs on the main thread only, once that thread is back in the
    interpreter — and the main thread here is the event loop, asleep in select with nothing to wake
    it. When the kernel hands the signal to another thread, that never happens, so the exit must not
    depend on which thread the signal reaches."""
    base, _ = live_server
    sig = getattr(signal, signame)
    with subprocess.Popen(
        [sys.executable, "-c", _MCP_SIGNALLED_ON_ANOTHER_THREAD, signame, base],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            code = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail(f"still running 20s after {signame} was delivered to a non-main thread")
        finally:
            if proc.poll() is None:
                proc.kill()
        assert code == 128 + sig, (code, proc.stderr.read()[-500:])


@pytest.mark.parametrize(
    "end, code",
    [
        pytest.param(
            "SIGHUP", 128 + getattr(signal, "SIGHUP", 0), marks=POSIX_SIGNALS, id="SIGHUP"
        ),
        pytest.param("SIGKILL", -getattr(signal, "SIGKILL", 9), marks=POSIX_SIGNALS, id="SIGKILL"),
        pytest.param("terminate", _TERMINATED, marks=pytest.mark.windows, id="terminate"),
    ],
)
def test_backlot_mcp_takes_its_server_down_when_it_is_ended(tmp_path, end, code):
    """The server `attach` starts goes with the process when a supervisor ends it, not only when
    stdin closes. SIGHUP is the signal whose default disposition would have ended this process
    instantly with the server left listening. SIGKILL, and `terminate()` on Windows, run nothing in
    this process (the comment on `serve()`'s stdin pipe says how the server still goes)."""
    if backlot_mcp.is_backlot(backlot_mcp.DEFAULT_URL):
        pytest.skip(
            f"a Backlot server is already on {backlot_mcp.DEFAULT_URL}; free it to run this"
        )
    env = python_child_env(BACKLOT_DATA_DIR=str(tmp_path / "data"))
    with _initialised_mcp("--source", "slack", env=env) as proc:
        try:
            if end == "terminate":
                proc.terminate()
            else:
                proc.send_signal(getattr(signal, end))
            exited = proc.wait(timeout=30)
            err = proc.stderr.read().decode()
        finally:
            if proc.poll() is None:
                proc.kill()
    assert exited == code, (exited, err[-500:])
    up = re.search(r"Backlot is up at http://127\.0\.0\.1:(\d+)", err)
    assert up, err
    port = int(up.group(1))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        except OSError:
            break
        time.sleep(0.2)
    else:
        pytest.fail(f"the server backlot mcp started on port {port} is still listening")


# `backlot mcp` with the readiness poll held: `serve()` has spawned its server but not yielded, so
# `attach` has nothing to close yet. The child's pid goes to stderr as `serve()` adds it to
# `_CHILDREN`, so the test can signal the parent inside that window without guessing at timing,
# and can check on the child afterwards. Patches the *driver* process only; `backlot.mcp.run` and
# `serve()` are the real ones.
_MCP_HELD_BEFORE_READY = """
import sys, time
import backlot.server as server
import backlot.mcp as mcp

class Announcing(list):
    def append(self, proc):
        super().append(proc)
        print(f"SPAWNED {proc.pid}", file=sys.stderr, flush=True)

server._CHILDREN = Announcing()
_warm, _since = server._warm, None

def held_warm(url, timeout):
    global _since
    _since = _since or time.monotonic()
    return time.monotonic() - _since > 10 and _warm(url, timeout)

server._warm = held_warm
mcp.run(["slack"])
"""


@pytest.mark.windows
def test_backlot_mcp_takes_down_a_server_it_spawned_but_had_not_yet_yielded(tmp_path):
    """Ending `backlot mcp` between `serve()`'s Popen and its yield must still end the server:
    `_started` is not set until the yield, and a client that gives up on a slow start ends it
    exactly then."""
    if backlot_mcp.is_backlot(backlot_mcp.DEFAULT_URL):
        pytest.skip(
            f"a Backlot server is already on {backlot_mcp.DEFAULT_URL}; free it to run this"
        )
    env = python_child_env(BACKLOT_DATA_DIR=str(tmp_path / "data"))
    child = None
    with subprocess.Popen(
        [sys.executable, "-c", _MCP_HELD_BEFORE_READY],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=env,
    ) as proc:
        try:
            deadline = time.monotonic() + 60
            while child is None:
                line = readline_within(proc.stderr, max(deadline - time.monotonic(), 0))
                assert line is not None, "no SPAWNED line within 60s"
                line = line.decode()
                if not line:
                    pytest.fail(f"backlot mcp ended before spawning a server, code {proc.poll()}")
                if line.startswith("SPAWNED "):
                    child = int(line.split()[1])
            proc.send_signal(signal.SIGTERM)
            code = proc.wait(timeout=30)
            err = proc.stderr.read().decode()
        finally:
            if proc.poll() is None:
                proc.kill()
    assert code == _TERMINATED, (code, err[-500:])
    assert "Backlot is up" not in err, "the signal missed the window it was meant to land in"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not _running(child):
            break
        time.sleep(0.2)
    else:
        os.kill(child, getattr(signal, "SIGKILL", signal.SIGTERM))
        pytest.fail(f"the server backlot mcp spawned (pid {child}) outlived it")


def test_backlot_mcp_advertises_only_the_sources_it_mounted(live_server):
    """`instructions` is derived from what was mounted. A fixed list would tell the model that a
    `--source` run's missing sources are there to call, and it would read every tool-not-found as
    its own mistake."""
    base, _ = live_server
    tools, instructions = asyncio.run(
        _tools_and_instructions(_mcp_params("--source", "slack", "--source", "s3", "--url", base))
    )
    assert {t.name.partition("_")[0] for t in tools} == {"slack", "s3"}
    assert "slack_*" in instructions and "s3_*" in instructions
    for absent in ("gmail_*", "notion_*", "linear_*", "atlassian_*"):
        assert absent not in instructions, instructions
    # the note about Atlassian's two products is part of that list, so it goes too
    assert "Confluence" not in instructions, instructions


def test_backlot_mcp_scopes_every_tool_call_to_the_user(live_server):
    """Over the real command, `--user` is who each call answers as: the same search finds the
    restricted message for the admin (no --user) and not for the person named."""
    base, settings = live_server
    user = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["users"][0]

    def finds_it(*who):
        return asyncio.run(
            _call(
                _mcp_params("--source", "slack", "--url", base, *who),
                tool_pred=lambda n: n == "search_messages",
                args={"query": "reorg"},  # the restricted people-confidential message
                ok_pred=lambda t: "headcount" in t,  # a word only that message carries
            )
        )

    assert finds_it()
    assert not finds_it("--user", user["email"])


def test_resolve_matches_an_email_case_insensitively(live_server):
    """Atlassian and Google both treat an address case-insensitively, so an email copied in the
    shape a Jira page displays it resolves to the same person — and carries the corpus's own
    spelling onward, which is what Atlassian's Basic header sends."""
    base, settings = live_server
    email = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["users"][0]["email"]
    assert email == email.lower(), email
    for spelling in (email, email.upper(), email.capitalize()):
        assert backlot_mcp.resolve(base, spelling).email == email, spelling


def test_backlot_mcp_refuses_an_email_the_corpus_does_not_know(live_server):
    """A name that resolves to nobody is refused, not quietly promoted to the admin — whose
    unfiltered view is exactly what a caller naming a person did not ask for."""
    base, _ = live_server
    out = subprocess.run(
        [sys.executable, "-m", "backlot", "mcp", "--url", base, "--user", "nobody@example.com"],
        env=python_child_env(),
        capture_output=True,
        text=True,
        timeout=120,
        encoding="utf-8",
    )
    assert out.returncode == 1, out
    assert "nobody@example.com" in out.stderr and "not one of the" in out.stderr, out.stderr


def test_backlot_mcp_starts_a_server_when_none_answers(tmp_path):
    """The one-line install: no `--url` and nothing on the default port, so the command starts a
    server itself — over the bundled corpus, the data dir being empty — says where on stderr, and
    takes it down when the client hangs up."""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    if backlot_mcp.is_backlot(backlot_mcp.DEFAULT_URL):
        # On a developer machine with `backlot serve` up, the command would attach to that server
        # instead — correct behaviour, but not the branch under test. CI never has the port taken.
        pytest.skip(
            f"a Backlot server is already on {backlot_mcp.DEFAULT_URL}; free it to run this"
        )

    errlog = tmp_path / "stderr.txt"
    params = _mcp_params(
        "--source", "slack", env=python_child_env(BACKLOT_DATA_DIR=str(tmp_path / "data"))
    )

    async def _list_channels():
        with open(errlog, "w", encoding="utf-8") as f:
            async with stdio_client(params, errlog=f) as (r, w):
                async with ClientSession(r, w) as sess:
                    await sess.initialize()
                    res = await sess.call_tool("conversations_list", {})
                    return "".join(getattr(c, "text", "") for c in res.content)

    body = json.loads(asyncio.run(_list_channels()))
    assert body["ok"] is True and body["channels"], body

    err = errlog.read_text(encoding="utf-8")
    assert "bundled hello-world corpus" in err, err
    up = re.search(r"Backlot is up at http://127\.0\.0\.1:(\d+)", err)
    assert up, err
    port = int(up.group(1))
    # The started server goes with the session. uvicorn takes a moment to unwind, so poll rather
    # than assert once — but not for long: a server still answering after this is a leak.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        except OSError:
            break
        time.sleep(0.2)
    else:
        pytest.fail(f"the server backlot mcp started on port {port} is still listening")


def test_backlot_mcp_reports_an_unusable_corpus_and_exits(tmp_path):
    """When the data dir holds something that is not a corpus, the server the command starts dies
    before answering. What reaches the terminal is that server's own diagnosis — which file, and
    the `backlot import` that would fix it — as an exit, not a traceback through contextlib."""
    (tmp_path / "db.sqlite").write_text("not a database", encoding="utf-8")
    out = subprocess.run(
        [sys.executable, "-m", "backlot", "mcp", "--source", "slack", "--data-dir", str(tmp_path)],
        env=python_child_env(),
        capture_output=True,
        text=True,
        timeout=120,
        encoding="utf-8",
    )
    assert out.returncode == 1, out
    assert "no usable corpus" in out.stderr and "backlot import" in out.stderr, out.stderr
    assert "Traceback" not in out.stderr, out.stderr


def test_backlot_mcp_refuses_an_unreachable_url():
    """An explicit `--url` that does not answer is an error, not a fallback: the caller named a
    server, and quietly serving a different corpus in its place would be the wrong kind of help."""
    out = subprocess.run(
        [sys.executable, "-m", "backlot", "mcp", "--url", "http://127.0.0.1:1"],
        env=python_child_env(),
        capture_output=True,
        text=True,
        timeout=60,
        encoding="utf-8",
    )
    assert out.returncode == 1, out
    assert "no Backlot server answers at http://127.0.0.1:1" in out.stderr
