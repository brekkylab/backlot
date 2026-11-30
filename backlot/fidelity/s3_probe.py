"""S3 is compared by asking the server, not by reading a document.

Every other source declares one path per operation in the spec its vendor publishes, so listing
the paths on each side and diffing them says something. S3 does not: it dispatches on the QUERY STRING. ``GET /{Bucket}`` is
ListObjects, ``GET /{Bucket}?list-type=2`` is ListObjectsV2, ``GET /{Bucket}?location`` is
GetBucketLocation, and ``?acl``, ``?policy``, ``?versioning`` and ninety more are each a different
operation at the same path. Backlot serves all of them from four catch-all routes that read the
query string themselves, so a path-and-parameter diff pairs every S3 operation with the same route
and reports a clean match every time — a green check that means nothing, which is worse than not
checking at all.

What can be asked instead is what the server actually answers, and every operation the model
sends to the S3 endpoint is asked; one it sends only to another endpoint is recorded ``missing``
unasked. A write must be refused with an error, since data enters Backlot only through
``backlot import``, and is recorded ``refused``. A read Backlot does not implement should be
refused with ``NotImplemented`` and is recorded ``missing``; one it does implement may answer
with an error, the 404 real gives a bucket with no CORS configuration for one, and that is its
answer only when it is the error real gives that operation (``REAL_ERRORS``); any other error is one
real does not give, and is reported. The failure this looks for above all is answering an operation
with some other operation's body. A caller asking for a bucket's versioning configuration and
receiving an object listing under a 200 gets no error, no log line, and a parse that quietly
produces nonsense — which is the exact failure this project exists to prevent, and it cannot be seen
in a document.

An operation is judged indistinguishable when its response has the same status, the same XML root
element AND the same set of child elements as the same path carrying no query at all. The child
set is what separates the two listings: ``?list-type=2`` and a bare bucket GET are both
``200 <ListBucketResult>``, but the V2 form carries ``KeyCount`` where the V1 one carries
``Marker``, so ListObjectsV2 is told apart from the fallthrough by what it answers rather than by
being exempted from the question. ListObjects is the bare form itself, so it carries no selector
and is asked only whether it is answered. An operation that really is answered by the catch-all
matches on all three — ``?session`` still does, and is acknowledged in the baseline, because real S3
answers the listing there too.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import re
from dataclasses import dataclass
from typing import Any, Mapping, Protocol
from urllib.parse import urlsplit

import httpx

from backlot import sigv4
from backlot.fidelity.errors import FidelityError
from backlot.fidelity.fetch import fetch_json
from backlot.fidelity.findings import BREAKING, GAP, Finding
from backlot.fidelity.surface import (
    IMPLEMENTED,
    MISSING,
    REFUSED,
    Measurement,
    OperationEntry,
    OperationSurface,
)

_ROOT = re.compile(r"<\??[a-zA-Z]*[^>]*>\s*<([A-Za-z][\w.-]*)")
# Element opens and closes, self-closing ones skipped: they open and close at once, so they never
# change the depth the walk above is counting.
_TAG = re.compile(r"<(/?)([A-Za-z][\w.-]*)(?:\s[^>]*?)?(?<!/)>")
_EMPTY_SHA = hashlib.sha256(b"").hexdigest()
# What real answers with an error for each read this probe asks, sent as ``probe`` sends it:
# signed, the query string the selector alone, no other header, at a bucket nobody configured and
# at an object in it. Measured 2026-09-30 against `s3.us-east-1.amazonaws.com` on a bucket this
# account created for it, and GetBucketDefaultStorageClass and GetPart the same way on 2026-11-30:
# real answered the other 29 of the model's 46 reads that carry a selector with a 200.
REAL_ERRORS = {
    "GetBucketCors": (404, "NoSuchCORSConfiguration"),
    "GetBucketLifecycle": (404, "NoSuchLifecycleConfiguration"),
    "GetBucketLifecycleConfiguration": (404, "NoSuchLifecycleConfiguration"),
    "GetBucketMetadataConfiguration": (404, "MetadataConfigurationNotFound"),
    "GetBucketMetadataTableConfiguration": (405, "V1APIsNotAllowed"),
    "GetObjectLockConfiguration": (404, "ObjectLockConfigurationNotFoundError"),
    "GetBucketPolicy": (404, "NoSuchBucketPolicy"),
    "GetBucketPolicyStatus": (404, "NoSuchBucketPolicy"),
    "GetBucketReplication": (404, "ReplicationConfigurationNotFoundError"),
    "GetBucketTagging": (404, "NoSuchTagSet"),
    "GetBucketWebsite": (404, "NoSuchWebsiteConfiguration"),
    "GetObjectAttributes": (400, "InvalidRequest"),
    "GetObjectLegalHold": (400, "InvalidRequest"),
    "GetObjectRetention": (400, "InvalidRequest"),
    "GetObjectTorrent": (405, "MethodNotAllowed"),
    "GetPart": (400, "InvalidRequest"),
    "ListParts": (404, "NoSuchUpload"),
}
_CODE = re.compile(r"<Code>([^<]*)</Code>")


class ProbeTarget(Protocol):
    """What this module needs of a source. Structural, so the registry can import this module
    without this module importing the registry."""

    spec_url: str

    def run(self, base_url: str, model: Mapping[str, Any], timeout: float) -> Measurement: ...


@dataclass(frozen=True)
class S3Operation:
    """One botocore operation, reduced to the request that selects it."""

    name: str
    method: str
    target: str  # "service" | "bucket" | "object"
    query: str
    # The path where it names no bucket or key but a word of its own: WriteGetObjectResponse's
    # `/WriteGetObjectResponse` is the one the model declares.
    literal: str = ""
    # The endpoint other than S3's that the model sends it to, and only there. Captured from
    # botocore 1.40.61 before sending (2026-10-15): ListDirectoryBuckets goes to
    # `s3express-control.us-east-1.amazonaws.com` signed for `s3express`, where the same `GET /`
    # at the S3 endpoint is ListBuckets; WriteGetObjectResponse to
    # `<RequestRoute>.s3-object-lambda.us-east-1.amazonaws.com` signed for `s3-object-lambda`. A
    # bucket operation flagged for the S3 Express control endpoint goes there only for a directory
    # bucket, and to the S3 endpoint for any other.
    elsewhere: str = ""

    @property
    def reads(self) -> bool:
        return self.method in ("GET", "HEAD")

    def __str__(self) -> str:
        # The operation's own name leads, because a query literal does NOT identify one:
        # GetBucketAnalyticsConfiguration and ListBucketAnalyticsConfigurations are both
        # `?analytics`, and a baseline keyed on the request alone would silence whichever it saw
        # second.
        where = self.literal or f"/{{{self.target}}}"
        request = f"{self.method} {where}" + (f"?{self.query}" if self.query else "")
        return f"{self.name}: {request}"


def _elsewhere(op: Mapping[str, Any], target: str) -> str:
    """The endpoint other than S3's an operation is sent to and only there, or ``""``."""
    flags = {
        name
        for name, param in (op.get("staticContextParams") or {}).items()
        if isinstance(param, dict) and param.get("value") is True
    }
    if "UseObjectLambdaEndpoint" in flags:
        return "the S3 Object Lambda endpoint"
    if "UseS3ExpressControlEndpoint" in flags and target == "service":
        return "the S3 Express control endpoint"
    return ""


def _required_query_member(shapes: Mapping[str, Any], op: Mapping[str, Any]) -> str:
    """The querystring member that selects an operation whose ``requestUri`` carries no ``?``.

    Five operations get a member here, the first of their required ones in name order, and that
    member alone is sent. UploadPart and UploadPartCopy require ``uploadId`` as well, so they go out
    as ``PUT ?partNumber``, which Backlot answers as PutObject. CopyObject gets none, as the member
    that selects it is a header, so it goes out as PutObject's request itself. Each is refused, as
    PutObject is.

    ListParts is the read among them: botocore gives it the same ``/{Bucket}/{Key+}`` as
    GetObject and selects it with a REQUIRED ``uploadId`` in the querystring. Read from the URI
    alone it comes out bare, and a bare form is never compared with the fallthrough — while the
    server answers it with the object body, which is the silent fallthrough this module exists to
    catch.

    Required only. GetObject's ``versionId`` and ListObjects' ``prefix`` are optional refinements
    of the bare operation, not a different operation, and treating them as selectors would ask the
    same request twice under two names.
    """
    shape = shapes.get((op.get("input") or {}).get("shape")) or {}
    required = set(shape.get("required") or ())
    selectors = sorted(
        member.get("locationName") or name
        for name, member in (shape.get("members") or {}).items()
        if name in required and member.get("location") == "querystring"
    )
    return selectors[0] if selectors else ""


def operations(model: Mapping[str, Any]) -> list[S3Operation]:
    """Every operation a botocore S3 service model declares, reads and writes."""
    shapes = model.get("shapes") or {}
    out = []
    for name, op in (model.get("operations") or {}).items():
        http = op.get("http") or {}
        method = (http.get("method") or "").upper()
        uri = http.get("requestUri") or "/"
        path, _, query = urlsplit(uri).path, *uri.partition("?")[1:]
        query = query or _required_query_member(shapes, op)
        if "{Key" in path:
            target = "object"
        elif "{Bucket" in path:
            target = "bucket"
        else:
            target = "service"
        literal = path if re.sub(r"\{[^}]*\}", "", path).strip("/") else ""
        out.append(S3Operation(name, method, target, query, literal, _elsewhere(op, target)))
    return sorted(out, key=lambda o: (o.target, o.query, o.name))


def _sign(method: str, url: str, access_key: str, secret: str, region: str = "us-east-1") -> dict:
    """A SigV4 Authorization header, built with the same module that verifies one."""
    parts = urlsplit(url)
    now = _dt.datetime.now(_dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    headers = {"host": parts.netloc, "x-amz-date": amz_date, "x-amz-content-sha256": _EMPTY_SHA}
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    signature = sigv4.expected_signature(
        secret,
        method,
        parts.path,
        parts.query,
        headers,
        signed_headers,
        _EMPTY_SHA,
        amz_date,
        date_stamp,
        region,
    )
    scope = f"{date_stamp}/{region}/s3/aws4_request"
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return headers


def _direct_children(text: str) -> frozenset[str]:
    """The tags one level inside the root, by depth rather than by name — the body is XML the
    server just produced, so a tag walk is enough and an XML parser is not needed here."""
    depth, out = 0, set()
    for closing, tag in _TAG.findall(text):
        if closing:
            depth -= 1
            continue
        if depth == 1:
            out.add(tag)
        depth += 1
    return frozenset(out)


def _shape(response: httpx.Response) -> tuple[int, str, frozenset[str]]:
    """What a response looks like from the outside: its status, XML root element and child tags.

    The children are a set, not a sequence: two pages of the same operation differ in how many
    ``Contents`` they carry and in whether a cursor is present, and none of that says the operation
    was answered by something else. What the set does catch is one operation's body arriving under
    another's name (see the module docstring)."""
    text = response.text.lstrip()
    match = _ROOT.match(text)
    if not match:
        return response.status_code, "(not xml)", frozenset()
    return response.status_code, match.group(1), _direct_children(text)


def probe(
    base_url: str,
    access_key: str,
    secret: str,
    ops: list[S3Operation],
    *,
    bucket: str,
    key: str,
    timeout: float = 20.0,
) -> Measurement:
    """Ask a running Backlot each of ``ops`` sent to the S3 endpoint, and classify what comes back;
    one sent only to another endpoint is recorded ``missing`` without being asked."""
    targets = {"service": "/", "bucket": f"/{bucket}", "object": f"/{bucket}/{key}"}

    def call(method: str, path: str, query: str) -> httpx.Response:
        url = f"{base_url.rstrip('/')}/s3{path}" + (f"?{query}" if query else "")
        # A request that never got an answer is not an answer to classify. Left to propagate it
        # would leave the command exiting 1, which a scheduled run reads as a divergence.
        try:
            return httpx.request(
                method, url, headers=_sign(method, url, access_key, secret), timeout=timeout
            )
        except httpx.HTTPError as e:
            raise FidelityError(
                f"{method} {url} went unanswered, so nothing was probed: {e}"
            ) from e

    # What each path answers with nothing selecting an operation. Anything matching it is being
    # served by the catch-all rather than by an implementation of the operation asked for.
    fallthrough = {t: _shape(call("GET", p, "")) for t, p in targets.items()}

    out: list[Finding] = []
    entries: list[OperationEntry] = []
    for op in ops:
        if op.elsewhere:
            # Not asked: Backlot serves the S3 endpoint, and what this would send there is another
            # operation's request.
            entries.append(OperationEntry(str(op), MISSING, op.name))
            out.append(
                Finding(
                    "missing_operation",
                    GAP,
                    str(op),
                    f"{op.name} is served only at {op.elsewhere}, which Backlot does not serve",
                )
            )
            continue
        response = call(op.method, op.literal or targets[op.target], op.query)
        answer = _shape(response)
        code = _CODE.search(response.text)
        refused = (answer[0], code.group(1) if code else "")
        status = IMPLEMENTED
        if not op.reads:
            if answer[0] >= 400:
                status = REFUSED
            else:
                out.append(
                    Finding(
                        "answered_write",
                        BREAKING,
                        str(op),
                        f"{op.name} is answered {answer[0]}, and Backlot serves no write: data "
                        "enters through `backlot import`, never through the vendor's API",
                    )
                )
        elif answer[0] >= 400 and refused[1] == "NotImplemented":
            status = MISSING
            out.append(
                Finding(
                    "missing_operation",
                    GAP,
                    str(op),
                    f"{op.name} is refused ({answer[0]} NotImplemented), which is an honest "
                    "answer for an operation Backlot does not serve",
                )
            )
        elif answer[0] >= 400 and refused != REAL_ERRORS.get(op.name):
            real = REAL_ERRORS.get(op.name)
            out.append(
                Finding(
                    "unexpected_error",
                    BREAKING,
                    str(op),
                    f"{op.name} is answered {refused[0]} {refused[1] or '(no code)'}, where real "
                    + (f"answers {real[0]} {real[1]}" if real else "answers it without an error"),
                )
            )
        # The bare form IS the fallthrough, so only an operation a query selects is told apart.
        elif op.query and answer == fallthrough[op.target]:
            status = MISSING
            out.append(
                Finding(
                    "silent_fallthrough",
                    BREAKING,
                    str(op),
                    f"{op.name} is answered {answer[0]} <{answer[1]}>, which is what the same path "
                    f"answers with no operation selected: Backlot neither implements it nor "
                    f"refuses it, so a caller parses another operation's body",
                )
            )
        entries.append(OperationEntry(str(op), status, op.name))
    return Measurement(
        sorted(out, key=lambda f: (f.severity != BREAKING, f.path, f.kind)),
        OperationSurface(tuple(sorted(entries, key=lambda e: e.operation))),
    )


def run(base_url: str, model: Mapping[str, Any], timeout: float = 20.0) -> Measurement:
    """Probe a running Backlot for every operation S3 declares at the S3 endpoint.

    This is what ``ProbeComparison.run`` points at, and it holds everything S3-specific: which
    credentials the probe signs with, and which bucket and object it aims at. The dispatcher knows
    only that a probe source fetches a vendor model, gets a server, and returns a measurement — so a
    second probe source is a new module and one more entry in the registry, with nothing to change
    here or there.
    """
    # Everything below talks to the server this just started, and a server that cannot be asked is
    # the same class of outcome as a vendor that cannot be asked: no comparison ran, so `backlot
    # diff` must exit 2 rather than let the failure surface as a divergence a scheduled run files a
    # bug for.
    try:
        credentials = httpx.get(f"{base_url}/_meta/users", timeout=timeout).json()
        access_key = credentials["admin_s3_access_key_id"]
        secret = credentials["admin_s3_secret_access_key"]
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as e:
        raise FidelityError(
            f"{base_url}/_meta/users served no S3 credentials to probe with: {e}"
        ) from e

    def read(path: str, query: str = "") -> str:
        url = f"{base_url}/s3{path}" + (f"?{query}" if query else "")
        try:
            return httpx.get(
                url, headers=_sign("GET", url, access_key, secret), timeout=timeout
            ).text
        except httpx.HTTPError as e:
            raise FidelityError(f"{url} could not be read to aim the probe: {e}") from e

    # Discovered through the API being probed, rather than out of the corpus: a bucket the probe
    # cannot reach as a client is a bucket the probe cannot ask questions about either.
    buckets = re.findall(r"<Name>([^<]+)</Name>", read("/"))
    if not buckets:
        raise FidelityError("the corpus serves no S3 bucket, so there is nothing to probe")
    bucket = buckets[0]
    keys = re.findall(r"<Key>([^<]+)</Key>", read(f"/{bucket}", "list-type=2"))
    if not keys:
        raise FidelityError(f"bucket {bucket!r} holds no object, so the object probes cannot run")
    return probe(
        base_url, access_key, secret, operations(model), bucket=bucket, key=keys[0], timeout=timeout
    )


def measure(source: "ProbeTarget", *, timeout: float = 120.0) -> Measurement:
    """This module's entry point: fetch the vendor model, start a server, and ask it.

    Fetching the model and starting the server happen here, which means they are shared by every
    probe: :class:`ProbeComparison` routes through this module, so a source needing a different
    corpus, a different port or no server at all would have to route somewhere else rather than
    only supply a different ``run``.
    """
    import backlot

    model = fetch_json(source.spec_url, timeout=timeout)
    # Backlot measuring itself is not anyone's use of it.
    with backlot.serve(telemetry=False) as server:
        return source.run(server.base_url, model, timeout)
