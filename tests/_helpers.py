"""Shared test machinery: build a corpus, serve it, and speak GraphQL to it.

Every HTTP test needs the same three steps — write records into a temp dir, point the app at that
dir, and drive it with a TestClient. The app reads ``BACKLOT_DATA_DIR`` through an ``lru_cache``d
``Settings``, so the cache has to be cleared on the way IN and again on the way OUT or a later test
module inherits this one's corpus. Eight copies of that dance lived in the test files, and the
env-restore half is exactly the part that is easy to get subtly wrong.

Deliberately NOT fixtures: most call sites need a client per corpus *inside* one test, not one
injected per test. ``tests/conftest.py`` still owns the fixtures over the shared ``SAMPLE`` corpus.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import importlib.util
import json
import os
import re
import socket
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest
import uvicorn
from starlette.testclient import TestClient as _StarletteTestClient
from uvicorn.server import ServerState

from backlot import protocol
from backlot.config import Settings, get_settings

# A value for every field a schema can ask for, so `complete` can answer any of them. A field
# missing here raises rather than guesses, which is how a new requirement announces itself.
_FIELD_VALUES = {
    "content": "Body text.",
    "title": "A title",
    "created": "2026-02-10T18:00:00Z",
    "updated": "2026-02-11T09:00:00Z",
    "author_email": "ava@acme.com",
    "key": "runbooks/oncall.md",
    "status": "In Progress",
    "issuetype": "Task",
    "reporter": "bob@acme.com",
    "state": "open",
    "identifier": "ENG-1",
    "properties": {"name": "Acme Health"},
    "duration": 30.0,
    "host_email": "ava@acme.com",
}
_CONTAINER_VALUES = {
    "slack": "incidents",
    "msteams": "Incidents",
    "gmail": "ops",
    "google_drive": "runbooks",
    "github": "gateway",
    "jira": "payments",
    "confluence": "handbook",
    "notion": "engineering",
    "s3": "eng-artifacts",
    "hubspot": "companies",
    "linear": "engineering",
    "fireflies": "all-hands",
}
# A required-property error about the RECORD, not about something inside it: a nested one carries
# the path it is about in brackets ("… [associations/0]: 'to' is a required property"), and reading
# that as a field of the record would have `complete` inventing an `associations` key called `to`.
_REQUIRED_RE = re.compile(r"^[^\[\]]*: '([^']+)' is a required property")


def _identifier_for(rec: dict) -> str:
    """A Linear identifier for a record that did not state one.

    The PREFIX comes from the team and the number from the document, because Linear's key space is
    per-team: one prefix may not span two teams, and two issues in one team may not share a number.
    A constant would break whichever rule the test was not about.
    """
    import hashlib

    team = "".join(ch for ch in str(rec.get("team") or "team") if ch.isalnum())
    seed = str(rec.get("doc_id") or rec.get("title") or "")
    number = int(hashlib.sha256(seed.encode()).hexdigest()[:6], 16) % 9000 + 1
    return f"{(team[:3] or 'TEA').upper()}-{number}"


def _seconds_after(when, offset: int):
    """``when`` plus ``offset`` seconds, in whichever form ``when`` was written."""
    from datetime import datetime, timedelta, timezone

    # Epoch seconds in either spelling: a corpus may write them as a number or as a string, and the
    # answer comes back the way the question was asked.
    if isinstance(when, (int, float)):
        return int(when) + offset
    text = str(when).strip()
    if text.lstrip("-").isdigit():
        return str(int(text) + offset)
    stamp = datetime.fromisoformat(text.replace("Z", "+00:00")) + timedelta(seconds=offset)
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def complete(source_type: str, _omit: frozenset[str] | set[str] = frozenset(), **overrides) -> dict:
    """A record that states everything its schema asks for, so a test can say only what it is about.

    Read off the schema rather than from a list kept here: a helper carrying its own copy of the
    required fields would keep handing out records that pass while the contract moved underneath it.
    The tests that are ABOUT the contract build their records by hand instead -- see
    ``tests/test_schema.py``.

    ``_omit`` names fields to leave unstated, for a test whose subject IS one missing field: the
    record is complete except for that, so the only error is the one being examined.
    """
    from backlot import store
    from backlot.validation import record_errors

    # A child row states its own author and second. Filled from the root's clock, one second apart,
    # so a thread the test did not date still reads in the order it was written.
    overrides = dict(overrides)
    root_second = overrides.get("created") or _FIELD_VALUES["created"]
    # The spacing each child array has: a slack reply lands a second after the message before it, a
    # gmail thread message an hour later, a comment a minute. Matching the source keeps a test that
    # asserts on the served time reading the number its source implies.
    for array, time_field, step in (
        ("comments", "created_ts", 60),
        ("replies", "created", 1),
        ("messages", "created", 3600),
        ("sentences", "start_time", 0),
    ):
        children = overrides.get(array)
        if not isinstance(children, list):
            continue
        filled = []
        for i, child in enumerate(children, start=1):
            if not isinstance(child, dict):
                filled.append(child)
                continue
            child = dict(child)
            if array == "sentences":
                child.setdefault(time_field, i - 1)
            else:
                child.setdefault("author_email", _FIELD_VALUES["author_email"])
                child.setdefault(time_field, _seconds_after(root_second, i * step))
            filled.append(child)
        overrides[array] = filled

    rec: dict = {"source_type": source_type}
    container = store.grouping_col(source_type)
    for _ in range(24):
        merged = {**rec, **overrides}
        missing = [m.group(1) for e in record_errors(merged) if (m := _REQUIRED_RE.search(e))]
        if not missing:
            return merged
        missing = [f for f in missing if f not in _omit]
        if not missing:
            return merged
        for field in missing:
            if field == container:
                rec[field] = _CONTAINER_VALUES[source_type]
            elif field == "identifier":
                rec[field] = _identifier_for(merged)
            elif field in _FIELD_VALUES:
                rec[field] = _FIELD_VALUES[field]
            else:
                raise AssertionError(
                    f"{source_type} now requires {field!r}; teach tests._helpers._FIELD_VALUES "
                    f"a value for it"
                )
    raise AssertionError(f"{source_type}: {record_errors({**rec, **overrides})}")


def served_id(source_type: str, seed: str):
    """The id a row with corpus ``doc_id == seed`` lands under, computed rather than looked up.

    A corpus's own identifier does not outlive the import, so a test cannot ask the DB
    "which row was `dsid_1`?". For the sources whose served id is a pure function of that
    identifier it does not need to: the same seed gives the same answer here as it did at import,
    which is what makes the value stable in the first place.

    Valid for gmail, google_drive, notion, linear, fireflies (never probed) and for confluence and
    hubspot (probed, but the probe only moves a row off its seed on a collision, which a
    fixture-sized corpus does not produce). NOT valid for github, jira or slack, whose key is
    assigned against the whole corpus — a test needing one of those reads it back off the row.
    """
    from backlot import store

    return store.id_seed(source_type)(seed)


def build_corpus(
    data_dir: Path,
    records: list[dict],
    *,
    name: str = "_corpus.jsonl",
    raw: bool = False,
    roster: dict | None = None,
) -> Settings:
    """Write ``records`` as a BYO-JSONL corpus under ``data_dir`` and load it into a fresh DB.

    Each record is completed against its schema first (see :func:`complete`), so a test states only
    the fields it is about. ``raw=True`` writes them as given, for the tests about refusal itself.
    ``roster`` is written as the roster sidecar the corpus loads with.
    """
    from backlot.importer.byo import load

    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(data_dir=data_dir)
    corpus = data_dir / name
    if not raw:
        records = [
            complete(**r) if isinstance(r, dict) and "source_type" in r else r for r in records
        ]
    corpus.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    roster_path = None
    if roster is not None:
        roster_path = data_dir / "_roster.yaml"
        roster_path.write_text(json.dumps(roster), encoding="utf-8")
    load(corpus, settings, roster=roster_path)
    return settings


@contextlib.contextmanager
def settings_put_back():
    """Puts back on exit the settings `get_settings` held on entry, as they were then; with none
    held on entry it holds none on exit, so the next read takes the environment as it is then.

    A client's lifespan sets the org its corpus recorded on the settings `get_settings` holds, and
    routers read the org off them as they answer (Teams builds its team id from it), so a client
    still open keeps answering for its own org across anything inside this that clears the cache.
    """
    outer = get_settings() if get_settings.cache_info().currsize else None
    try:
        yield
    finally:
        get_settings.cache_clear()
        if outer is not None:
            restored = get_settings()
            for name in type(outer).model_fields:
                setattr(restored, name, getattr(outer, name))


class TestClient(_StarletteTestClient):
    """Starlette's test client, with ``scope["path"]`` the ``scope["raw_path"]`` the client sent
    decoded once, as uvicorn decodes a request target. Starlette's transport (1.6.0) unquotes
    httpx's ``URL.path``, which httpx has already decoded, so `%252F` would reach the app as `/`
    where uvicorn hands it `%2F`."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        app = self._transport.app

        async def decoded_once(scope, receive, send):
            if scope["type"] in ("http", "websocket"):
                raw_path = scope["raw_path"].decode("latin-1")
                scope = {**scope, "path": urllib.parse.unquote(raw_path)}
            await app(scope, receive, send)

        self._transport.app = decoded_once


@contextlib.contextmanager
def client_for(settings: Settings, *, reload: bool = True):
    """A TestClient whose app is pointed at ``settings``, with the env and the settings
    `get_settings` holds put back on exit (`settings_put_back`).

    ``backlot.main`` is re-imported first, so each client starts its lifespan on an app of its own.
    The lifespan puts its connection on ``app.state`` and closes it on exit, so two clients open on
    one app would both read the second one's database, and once the second exits the first reads a
    closed one; the Slack router's caches on ``app.state`` also outlive the client that built them.
    ``reload=False`` serves the app ``backlot.main`` holds without re-importing it.
    """
    prev = os.environ.get("BACKLOT_DATA_DIR")
    with settings_put_back():
        os.environ["BACKLOT_DATA_DIR"] = str(settings.data_dir)
        get_settings.cache_clear()
        try:
            import backlot.main as main_module

            if reload:
                main_module = importlib.reload(main_module)
            with TestClient(main_module.app) as c:
                yield c
        finally:
            if prev is None:
                os.environ.pop("BACKLOT_DATA_DIR", None)
            else:
                os.environ["BACKLOT_DATA_DIR"] = prev


def python_child_env(**extra: str) -> dict[str, str]:
    """The environment for a Python child process whose output a test reads as UTF-8."""
    return {**os.environ, "PYTHONIOENCODING": "utf-8", **extra}


def script_module(name: str):
    """`scripts/<name>.py` as a module, loaded by path since `scripts/` is not a package. Named
    `scripts.<name>` so that pyproject.toml's EncodingWarning filter, which goes by module name,
    reaches it."""
    spec = importlib.util.spec_from_file_location(
        f"scripts.{name}", Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Delivering a POSIX signal, which Windows cannot: it has no SIGHUP and no `signal.pthread_kill`,
# and its `Popen.send_signal` takes SIGTERM (sent as `Popen.terminate()`), CTRL_C_EVENT and
# CTRL_BREAK_EVENT, and refuses the rest.
POSIX_SIGNALS = pytest.mark.skipif(
    sys.platform == "win32", reason="delivers a POSIX signal, which Windows has no equivalent of"
)


def readline_within(pipe, timeout: float) -> bytes | None:
    """One line from a child's ``pipe``, or None when none arrives within ``timeout`` seconds.

    A thread does the read, because ``select`` on a pipe is POSIX only: Windows' takes sockets, and
    a pipe there raises WinError 10038. A read that times out stays pending on that thread, so a
    test that gets None has to end the child rather than read the pipe again."""
    line: list[bytes] = []
    reader = threading.Thread(target=lambda: line.append(pipe.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    return line[0] if line else None


def read_within(pipe, timeout: float) -> bytes:
    """What a child's ``pipe`` carries until every process holding it has closed it, or what has
    arrived when ``timeout`` seconds pass. The read runs on a thread in chunks, so the bytes that
    arrived are returned even when a process keeps the pipe open past ``timeout``. The thread reads
    a duplicate of the pipe's descriptor and closes it when the pipe ends, so ``pipe`` can be closed
    while that read still waits: on Windows, closing the descriptor a read is waiting on waits for
    that read to return (Python 3.14.0, 2026-11-09)."""
    chunks: list[bytes] = []
    fd = os.dup(pipe.fileno())

    def drain() -> None:
        try:
            while chunk := os.read(fd, 65536):
                chunks.append(chunk)
        finally:
            os.close(fd)

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    reader.join(timeout)
    return b"".join(chunks)


def gql(client, path: str, query: str, token: str | None = None, **variables):
    """POST a GraphQL document and return the raw response.

    ``token`` goes onto Authorization VERBATIM — Linear accepts a scheme-less API key, so the
    caller decides whether to prefix ``Bearer`` and a test can assert on either spelling. The
    response, not the parsed body, because several tests assert on the status code.
    """
    body: dict = {"query": query}
    if variables:
        body["variables"] = variables
    headers = {"Authorization": token} if token is not None else {}
    return client.post(path, json=body, headers=headers)


# The bytes the credential sweeps put into `Authorization`: each latin-1 byte but the control
# characters other than the tab, whose answers, where they were sent, are in
# `backlot.auth.api_key_token`.
SWEPT_BYTES = (0x09, *range(0x20, 0x7F), *range(0x80, 0x100))


class WithTheKey(bytes):
    """A GraphQL vendor's answer with the key, at ``status``, to a body it answers once it has read
    the credential; without the key the body draws the vendor's refusal of the credential."""

    def __new__(cls, answer: bytes, status: int = 400):
        self = super().__new__(cls, answer)
        self.status = status
        return self


def read_answer(reader) -> tuple[int, dict[str, str], bytes] | None:
    """One answer off ``reader``, by its `Content-Length` or its chunks, or ``None`` where the
    connection closed ahead of it."""
    if not (status_line := reader.readline()):
        return None
    headers = {}
    while (line := reader.readline()) not in (b"\r\n", b""):
        name, _, value = line.decode("latin-1").partition(":")
        headers[name.strip().lower()] = value.strip()
    if headers.get("transfer-encoding") == "chunked":
        body = b""
        while size := int(reader.readline().split(b";")[0], 16):
            body += reader.read(size)
            reader.readline()
        reader.readline()
    else:
        body = reader.read(int(headers.get("content-length", 0)))
    return int(status_line.split()[1]), headers, body


def raw_request(
    method: str | bytes,
    target: str | bytes,
    authorization: str | bytes | None = None,
    *,
    times: int = 1,
    headers: bytes = b"",
    body: bytes | None = None,
    host: bytes | None = b"x",
) -> bytes:
    """An HTTP/1.1 request for :func:`raw_exchange`: ``target`` as written, ``host`` as the `Host`
    or none where it is ``None``, the `Authorization` value ``times`` times, ``headers`` (whole
    lines), and with a ``body`` its `Content-Type: application/json` and `Content-Length` ahead of
    it. A `str` is sent as its latin-1 bytes."""
    method, target, authorization = (
        v.encode("latin-1") if isinstance(v, str) else v for v in (method, target, authorization)
    )
    request = b"%s %s HTTP/1.1\r\n" % (method, target)
    if host is not None:
        request += b"Host: %s\r\n" % host
    if authorization is not None:
        request += b"Authorization: %s\r\n" % authorization * times
    request += headers
    if body is not None:
        request += b"Content-Type: application/json\r\nContent-Length: %d\r\n" % len(body)
    return request + b"\r\n" + (body or b"")


def raw_exchange(base_url: str, request: bytes) -> tuple[int, dict[str, str], bytes]:
    """``request`` written as it is to the server at ``base_url``, and its answer: for a target a
    client library would resolve, escape or refuse before sending it."""
    url = urllib.parse.urlsplit(base_url)
    with socket.create_connection((url.hostname, url.port), timeout=10) as c:
        c.sendall(request)
        return read_answer(c.makefile("rb"))


class RecordingTransport(asyncio.Transport):
    """A connection that keeps what a protocol run in this process writes to it, and whether the
    protocol closed it."""

    def __init__(self) -> None:
        super().__init__()
        self.written = b""
        self.closed = False

    def get_extra_info(self, name, default=None):
        return default

    def write(self, data) -> None:
        self.written += data

    def close(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed

    def pause_reading(self) -> None:
        pass

    def resume_reading(self) -> None:
        pass


@contextlib.contextmanager
def in_process(app):
    """``backlot.protocol.Protocol`` in front of ``app`` in this process, on an event loop of its
    own, connected to a :class:`RecordingTransport`: the protocol, the transport and the loop. The
    app's tasks are cancelled and the loop closed on the way out."""
    loop = asyncio.new_event_loop()
    state = ServerState()
    try:
        config = uvicorn.Config(app, http=protocol.Protocol, lifespan="off", log_config=None)
        served = protocol.Protocol(config, state, {}, _loop=loop)
        transport = RecordingTransport()
        served.connection_made(transport)
        yield served, transport, loop
    finally:
        for task in state.tasks:
            task.cancel()
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()


def sent_as(client, method: str, path: str, headers, content=None, bare: bool = False):
    """``method`` on ``path`` with each header's latin-1 bytes as sent, ``headers`` a mapping or a
    sequence of pairs, which can name a header twice. The TestClient re-encodes a header's bytes
    above 0x7F as UTF-8 (`\\x85` reaches the app as `\\xc2\\x85`), where httpx's own
    `ASGITransport` hands the app what it was given, over the app the fixture started. ``bare``
    leaves out the headers httpx sends unasked, `Accept: */*` among them, and with no ``content``
    the `Content-Length: 0` it puts on a POST."""
    import asyncio

    import httpx

    pairs = headers.items() if isinstance(headers, dict) else headers
    raw = [(name.encode("latin-1"), value.encode("latin-1")) for name, value in pairs]

    async def send():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            if bare:
                c.headers.clear()
            request = c.build_request(method, path, headers=raw, content=content)
            if bare and content is None:
                request.headers.pop("content-length", None)
            return await c.send(request)

    return asyncio.run(send())


class Matching:
    """A header value a table expects by its shape: equal to each string ``pattern`` matches in
    full, where the value is the vendor's own each time (an id, a count, a moment)."""

    def __init__(self, pattern: str):
        self.pattern = re.compile(pattern)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and self.pattern.fullmatch(other) is not None

    def __repr__(self) -> str:
        return f"Matching({self.pattern.pattern!r})"


class Chunked(bytes):
    """A body :func:`sent_as` sends in chunks, with no `Content-Length`."""

    async def chunks(self):
        yield bytes(self)


def outcome(call, *args, **kwargs):
    """What ``call(*args, **kwargs)`` returns, or the name of the exception it raises. A table test
    that records each row's answer with it compares every row after its loop, a row the code under
    test raises for among them, where the raise would end the loop at that row."""
    try:
        return call(*args, **kwargs)
    except Exception as e:
        return f"raised {type(e).__name__}"


#: The headers api.hubapi.com and api.notion.com sent with Cloudflare's 403 block page, and
#: `Connection` absent: neither closed the connection.
CLOUDFLARE_BLOCK_HEADERS = {
    "content-type": "text/html; charset=UTF-8",
    "cache-control": "private, max-age=0, no-store, no-cache, must-revalidate, post-check=0, "
    "pre-check=0",
    "expires": "Thu, 01 Jan 1970 00:00:01 GMT",
    "referrer-policy": "same-origin",
    "x-frame-options": "SAMEORIGIN",
    "connection": None,
}


def cloudflare_blocked(r) -> tuple:
    """``r``'s status, the headers of :data:`CLOUDFLARE_BLOCK_HEADERS` and the SHA-256 of its body
    with its Ray ID read as `<RAY>` and the address `sent_as` sends from as `<IP>`."""
    body = re.sub(
        rb'(Cloudflare Ray ID: <strong class="font-semibold">)[0-9a-f]{16}(</strong>)',
        rb"\1<RAY>\2",
        r.content,
    )
    body = re.sub(
        rb'(<span class="hidden" id="cf-footer-ip">)127\.0\.0\.1(</span>)', rb"\1<IP>\2", body
    )
    headers = {name: r.headers.get(name) for name in CLOUDFLARE_BLOCK_HEADERS}
    return r.status_code, headers, hashlib.sha256(body).hexdigest()


def http_row(method, target, sent, body, credential, status, media_type, answer, id, answered=None):
    """A row of an HTTP layer's table: the request, the credential, and the answer, ``answered``
    naming headers on it. ``target`` is a path after the vendor's prefix where it starts with a
    slash, and what follows the endpoint's path where it does not."""
    return pytest.param(
        method, target, sent, body, credential, status, media_type, answer, answered or {}, id=id
    )


def selected_fields(document: str, *path: str) -> set[str]:
    """The field names ``document`` selects at ``path`` — for asserting on a generated selection
    set (``backlot.graphql.mcp_tools``) by shape rather than by substring."""
    from graphql import parse

    node = parse(document).definitions[0]
    for step in path:
        node = next(s for s in node.selection_set.selections if s.name.value == step)
    return {s.name.value for s in node.selection_set.selections}


def selected_field_count(document: str) -> int:
    """How many field nodes ``document`` selects, at every level."""
    from graphql import parse

    def walk(node) -> int:
        selections = getattr(node, "selection_set", None)
        return 0 if selections is None else sum(1 + walk(s) for s in selections.selections)

    return walk(parse(document).definitions[0])


def db_count(conn, source_type, **kw) -> int:
    """The stored row count a crawl's completeness assertion is checked against."""
    from backlot import store

    return store.count_documents(conn, source_type, **kw)


def tok(tokens_yaml, email: str) -> str:
    """One user's bearer token out of ``tokens.yaml``."""
    return next(u["token"] for u in tokens_yaml["users"] if u["email"] == email)


def tiny_corpus(tmp_path, records, *, roster: dict | None = None):
    """One small corpus in ``tmp_path``. Many shape tests call a router's response builder against
    the resulting rows rather than over HTTP, so they want the settings, not a client."""
    return build_corpus(tmp_path, records, name="corpus.jsonl", roster=roster)


@contextlib.contextmanager
def corpus_client(tmp_path, records, *, roster: dict | None = None):
    """``records`` built and served, yielding ``(client, settings)`` — the GraphQL tests need the
    admin token off the settings alongside the client."""
    settings = tiny_corpus(tmp_path, records, roster=roster)
    with client_for(settings) as client:
        yield client, settings


def bare_request():
    """A minimal Starlette Request, for response builders that only read the URL."""
    from starlette.requests import Request

    return Request(
        {
            "type": "http",
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("backlot", 80),
            "path": "/",
        }
    )


def epoch_of(iso: str) -> int:
    """An ISO-8601 string as unix seconds."""
    from datetime import datetime

    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


# --- per-vendor crawlers -----------------------------------------------------------------------
# Small page sizes on purpose, so each one exercises its vendor's pagination. Shared because two
# kinds of test need them: each source's "an admin crawl reaches every stored document", and the
# cross-cutting check that a non-admin's crawl is a strict subset of the admin's.


def crawl_slack(client, headers):
    total, cursor = 0, None
    channels = []
    while True:
        # Both channel types, because Slack's own default is `public_channel` alone — a crawler
        # that omits `types` reaches no private channel, on Backlot or on the real API.
        data = {"limit": 8, "types": "public_channel,private_channel"}
        if cursor:
            data["cursor"] = cursor
        j = client.post("/slack/api/conversations.list", headers=headers, data=data).json()
        channels += j["channels"]
        cursor = j["response_metadata"]["next_cursor"]
        if not cursor:
            break
    for ch in channels:
        ccur = None
        while True:
            d = {"channel": ch["id"], "limit": 50}
            if ccur:
                d["cursor"] = ccur
            h = client.post("/slack/api/conversations.history", headers=headers, data=d).json()
            for m in h["messages"]:
                total += 1
                if m.get(
                    "reply_count"
                ):  # a thread root — its replies come from conversations.replies
                    r = client.post(
                        "/slack/api/conversations.replies",
                        headers=headers,
                        data={"channel": ch["id"], "ts": m["ts"]},
                    ).json()
                    total += len(r["messages"]) - 1  # thread includes the root we already counted
            # Terminates on the ABSENCE of response_metadata, not on an empty cursor inside it:
            # conversations.history omits the key entirely on a last page, so a client that
            # subscripts it unconditionally raises against real Slack.
            ccur = (h.get("response_metadata") or {}).get("next_cursor")
            if not ccur:
                break
    return total


def crawl_hubspot(client, headers, object_type, limit=2, archived=False):
    """Cursor-paginate one CRM object type. Terminates on the ABSENCE of paging.next — which is
    exactly how the official client's fetch_all decides it is done, so a server that always emits
    paging.next would hang a real client rather than error."""
    out, after = [], None
    while True:
        params = {"limit": limit}
        if archived:
            params["archived"] = "true"
        if after:
            params["after"] = after
        j = client.get(
            f"/hubspot/crm/v3/objects/{object_type}", headers=headers, params=params
        ).json()
        out += j["results"]
        nxt = (j.get("paging") or {}).get("next")
        if not nxt:
            break
        after = nxt["after"]
    return out


# --- crawlers (small page sizes to exercise pagination) -------------------------


def crawl_gmail(client, headers, user="me"):
    ids, token = [], None
    while True:
        p = {"maxResults": 7}
        if token:
            p["pageToken"] = token
        j = client.get(f"/gmail/v1/users/{user}/messages", headers=headers, params=p).json()
        ids += [m["id"] for m in j.get("messages", [])]
        token = j.get("nextPageToken")
        if not token:
            break
    return ids


def crawl_drive(client, headers):
    ids, token = [], None
    while True:
        p = {"pageSize": 7}
        if token:
            p["pageToken"] = token
        j = client.get("/drive/v3/files", headers=headers, params=p).json()
        ids += [f["id"] for f in j.get("files", [])]
        token = j.get("nextPageToken")
        if not token:
            break
    return ids


def crawl_github_repo(client, headers, org, repo):
    out, page = [], 1
    while True:
        r = client.get(
            f"/github/repos/{org}/{repo}/issues",
            headers=headers,
            params={"per_page": 5, "page": page, "state": "all"},
        )
        body = r.json()
        out += body
        if 'rel="next"' not in r.headers.get("Link", ""):
            break
        page += 1
    return out


def crawl_jira(client, headers):
    out, token = [], None
    while True:
        # real refuses an empty `jql` outright, and an `ORDER BY` is not a search restriction:
        # `order by created` draws the same refusal (measured 2026-09-16). `project is not EMPTY`
        # is a 200 there and restricts nothing here either, since `_project_from_jql` leaves an
        # `is` clause unread.
        #
        # The crawl reads each issue's key, so it asks for a field: with no `fields` a search
        # issue is the id alone (see `_jira_issue`).
        p = {"maxResults": 6, "jql": "project is not EMPTY", "fields": "summary"}
        if token:
            p["nextPageToken"] = token
        j = client.get("/atlassian/rest/api/3/search/jql", headers=headers, params=p).json()
        out += j["issues"]
        if j.get("isLast", True):
            break
        token = j["nextPageToken"]
    return out


def crawl_confluence(client, headers):
    out, start, limit = [], 0, 7
    while True:
        j = client.get(
            "/atlassian/wiki/rest/api/content",
            headers=headers,
            params={"start": start, "limit": limit, "expand": "body.storage"},
        ).json()
        out += j["results"]
        if "next" not in j.get("_links", {}):
            break
        start += limit
    return out


def padded_query(length: int) -> bytes:
    """A GraphQL body asking for ``__typename``, padded out to ``length`` bytes."""
    head, tail = b'{"query":"{ __typename }","pad":"', b'"}'
    return head + b"a" * (length - len(head) - len(tail)) + tail
