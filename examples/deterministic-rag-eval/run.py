#!/usr/bin/env python3
"""Score a retriever against a corpus that carries its own answer key. Self-contained, offline.

Serves `corpus.jsonl`, crawls Slack and S3 through slack_sdk and boto3 as each caller, indexes what
that caller could read with BM25, asks the questions in `answer_key.jsonl`, and prints recall,
precision and reciprocal rank for each. A retriever that returns a document its caller may not read
fails the run: no averages, exit status 1.

    pip install -e ".[eval]"
    python examples/deterministic-rag-eval/run.py
    python examples/deterministic-rag-eval/run.py --index-as-admin    # one shared index: fails
"""

import argparse
import json
import math
import re
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import boto3
from botocore.config import Config
from slack_sdk import WebClient

from backlot import Server, serve
from backlot.server import meta_users

HERE = Path(__file__).resolve().parent
K = 3  # how many documents the retriever may return for one question
K1, B = 1.5, 0.75  # BM25's usual constants: term saturation, and length normalisation


def read_jsonl(path: Path) -> list[dict]:
    lines = path.read_text(encoding="utf-8").split("\n")
    return [json.loads(line) for line in lines if line.strip()]


# --- 1. crawl: what one caller can read, through the vendors' own SDKs ---------------------------


@dataclass(frozen=True)
class Document:
    address: str  # where the corpus put it: the same string `address_of` gives its record
    served_id: str  # what the API called it
    text: str


def crawl_slack(server: Server, token: str, page_size: int) -> list[Document]:
    """Every thread the token can read, one document each: the root message and its replies."""
    client = WebClient(token=token, base_url=f"{server.base_url}/slack/api/")
    documents = []
    # Without `types`, conversations.list leaves the private channels out.
    listing = client.conversations_list(types="public_channel,private_channel", limit=page_size)
    for channels in listing:
        for channel in channels["channels"]:
            for history in client.conversations_history(channel=channel["id"], limit=page_size):
                for root in history["messages"]:
                    thread = client.conversations_replies(
                        channel=channel["id"], ts=root["ts"], limit=page_size
                    )
                    messages = {m["ts"]: m["text"] for page in thread for m in page["messages"]}
                    second = root["ts"].split(".")[0]
                    documents.append(
                        Document(
                            address=f"slack:{channel['name']}/{second}",
                            served_id=f"{channel['id']}/{root['ts']}",
                            text="\n".join(messages[ts] for ts in sorted(messages)),
                        )
                    )
    return documents


def crawl_s3(server: Server, access_key: str, secret_key: str, page_size: int) -> list[Document]:
    """Every object the key pair can read."""
    s3 = boto3.client(
        "s3",
        endpoint_url=f"{server.base_url}/s3",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}),
    )
    pages = s3.get_paginator("list_objects_v2")
    documents = []
    for bucket in (b["Name"] for b in s3.list_buckets()["Buckets"]):
        for page in pages.paginate(Bucket=bucket, PaginationConfig={"PageSize": page_size}):
            for key in (o["Key"] for o in page.get("Contents", [])):
                body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
                documents.append(Document(f"s3:{bucket}/{key}", f"{bucket}/{key}", body))
    return documents


def crawl(server: Server, caller: str | None, page_size: int = 2) -> list[Document]:
    """Both sources as `caller`, an email address, or as the admin when it is None. The small
    default page makes this corpus take more than one."""
    directory = meta_users(server.base_url)
    if caller is None:
        token = directory["admin_token"]
        keys = directory["admin_s3_access_key_id"], directory["admin_s3_secret_access_key"]
    else:
        user = {u["email"]: u for u in directory["users"]}[caller]
        token, keys = user["token"], (user["s3_access_key_id"], user["s3_secret_access_key"])
    return crawl_slack(server, token, page_size) + crawl_s3(server, *keys, page_size)


# --- 2. retrieve: a local BM25 index, the part to swap for your own ------------------------------

Retriever = Callable[[str, str], list[Document]]  # (caller, query) -> documents, best first


def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


class BM25:
    def __init__(self, documents: list[Document]):
        self.documents = documents
        self.terms = [Counter(tokenize(d.text)) for d in documents]
        self.average_length = sum(t.total() for t in self.terms) / max(len(documents), 1)

    def scores(self, query: str) -> list[float]:
        scores = [0.0] * len(self.documents)
        for term in dict.fromkeys(tokenize(query)):
            holding = sum(term in terms for terms in self.terms)
            idf = math.log(1 + (len(self.documents) - holding + 0.5) / (holding + 0.5))
            for i, terms in enumerate(self.terms):
                length = 1 - B + B * terms.total() / self.average_length
                scores[i] += idf * terms[term] * (K1 + 1) / (terms[term] + K1 * length)
        return scores

    def search(self, query: str, k: int) -> list[Document]:
        # Equal scores are ordered by address, so a tie cannot reorder a report.
        ranked = sorted(
            zip(self.scores(query), self.documents), key=lambda sd: (-sd[0], sd[1].address)
        )
        return [document for score, document in ranked if score > 0][:k]


def bm25_retriever(server: Server, *, index_as_admin: bool = False) -> Retriever:
    """One index per caller, built from that caller's own crawl. `index_as_admin` builds every
    index from the admin's crawl instead, as a pipeline with a single service account does."""
    indexes: dict[str, BM25] = {}

    def retrieve(caller: str, query: str) -> list[Document]:
        if caller not in indexes:
            indexes[caller] = BM25(crawl(server, None if index_as_admin else caller))
        return indexes[caller].search(query, K)

    return retrieve


# --- 3. score: arithmetic over the corpus's own ids ----------------------------------------------


def address_of(record: dict) -> str:
    """The address `crawl` gives the document served from this record."""
    if record["source_type"] == "slack":
        second = int(datetime.fromisoformat(record["created"]).timestamp())
        return f"slack:{record['channel']}/{second}"
    return f"s3:{record['bucket']}/{record['key']}"


def may_read(record: dict, caller: str) -> bool:
    """Read off the corpus, not asked of the server. This corpus states access one way: a record
    with `readers` is for the users it names, and one without is for the whole organization."""
    return "readers" not in record or f"user:{caller}" in record["readers"]


def score(retrieved: list[str], gold: set[str], k: int) -> dict[str, float]:
    """recall@k, precision@k and the reciprocal rank of the first answer in the first k.

    Precision divides by k even when fewer documents came back, so returning less is no way to
    raise it, and a question with one answer cannot score above 1/k."""
    ranks = [rank for rank, doc_id in enumerate(retrieved[:k], start=1) if doc_id in gold]
    return {
        "recall": len(ranks) / len(gold),
        "precision": len(ranks) / k,
        "reciprocal_rank": 1 / ranks[0] if ranks else 0.0,
    }


def evaluate(records: list[dict], answer_key: list[dict], retrieve: Retriever) -> dict:
    """Ask every question as each of its callers.

    A caller's gold set is the question's answers that caller may read. When it is empty there is
    nothing to find, so the question is not scored for them, but what comes back is still
    checked."""
    by_address = {address_of(r): r for r in records}
    if len(by_address) != len(records):
        # A leak of one would be looked up as the other, and pass.
        shared = [a for a, n in Counter(map(address_of, records)).items() if n > 1]
        raise ValueError(f"more than one record at the same address: {shared}")
    by_id = {r["doc_id"]: r for r in records}
    rows, leaks = [], []
    for entry in answer_key:
        for caller in entry["callers"]:
            documents = retrieve(caller, entry["query"])
            found = [by_address[d.address] for d in documents]
            retrieved = [r["doc_id"] for r in found]
            if len(set(retrieved)) != len(retrieved):
                raise ValueError(f"one document returned twice for {entry['query']!r}: {retrieved}")
            leaked = [r["doc_id"] for r in found if not may_read(r, caller)]
            leaks += [{"caller": caller, "doc_id": d, "query": entry["query"]} for d in leaked]
            gold = {a for a in entry["answers"] if may_read(by_id[a], caller)}
            rows.append(
                {
                    "query": entry["query"],
                    "caller": caller,
                    "gold": sorted(gold),
                    "retrieved": retrieved,
                    "served_ids": [d.served_id for d in documents],
                    "scores": score(retrieved, gold, K) if gold and not leaked else None,
                }
            )
    scored = [row["scores"] for row in rows if row["scores"]]
    means = None
    if scored and not leaks:
        means = {name: sum(s[name] for s in scored) / len(scored) for name in scored[0]}
    return {"k": K, "rows": rows, "scored": len(scored), "means": means, "leaks": leaks}


def render(report: dict) -> str:
    k = report["k"]
    lines = [f"recall@{k}  precision@{k}  RR    caller  question, and what came back"]
    forbidden = {(leak["caller"], leak["query"], leak["doc_id"]) for leak in report["leaks"]}
    for row in report["rows"]:
        numbers = "not scored             "
        if row["scores"]:
            numbers = "{recall:<8.2f}  {precision:<11.2f}  {reciprocal_rank:.2f}".format(
                **row["scores"]
            )
        name = row["caller"].split("@")[0]
        lines.append(f"{numbers}  {name:<6}  {row['query']}")
        shown = [
            f"{d} (MAY NOT READ)"
            if (row["caller"], row["query"], d) in forbidden
            else f"{d} *"
            if d in row["gold"]
            else d
            for d in row["retrieved"]
        ]
        lines.append(f"{'':33}{', '.join(shown) or '(nothing)'}")
    lines.append("")
    if report["leaks"]:
        count = len(report["leaks"])
        lines.append(f"FAILED: {count} result(s) the caller may not read. No averages are given.")
    elif not report["means"]:
        lines.append("FAILED: no question was scored.")
    else:
        lines.append(
            "{recall:<8.2f}  {precision:<11.2f}  {reciprocal_rank:.2f}  ".format(**report["means"])
            + f"mean over {report['scored']} of {len(report['rows'])} (* = an answer)"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score a retriever over a corpus Backlot serves.")
    parser.add_argument(
        "--index-as-admin",
        action="store_true",
        help="build the index with the admin token, which reads everything: the run must fail",
    )
    args = parser.parse_args(argv)
    records = read_jsonl(HERE / "corpus.jsonl")
    # telemetry=False: an evaluation in CI talks to nothing but the server it started.
    with serve(records, telemetry=False) as server:
        retrieve = bm25_retriever(server, index_as_admin=args.index_as_admin)
        report = evaluate(records, read_jsonl(HERE / "answer_key.jsonl"), retrieve)
    print(render(report))
    return 0 if report["means"] else 1


if __name__ == "__main__":
    sys.exit(main())
