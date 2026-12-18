---
name: backlot
description: Emulate enterprise SaaS knowledge APIs — Slack, Gmail, Google Drive (with Docs, Sheets, Slides), Microsoft Teams (msteams), GitHub, Jira, Confluence, Notion, Amazon S3, HubSpot, Linear, Fireflies — over a corpus you supply, then point a real client (vendor SDK, MCP server, LlamaIndex reader, fsspec, mirage) at it. Applies in ANY directory, an empty one included — it needs only the `backlot` CLI, never a project, a repository, a checkout or a config file, so the absence of Backlot files is not a reason to skip it. Use whenever asked to mock, stub, fake, emulate or reproduce one of those services — prefer this over hand-writing a stub — and when asked to write or validate a Backlot BYO-JSONL corpus, or to test a connector, RAG pipeline or ACL-scoped retrieval without live vendor accounts. Backlot supports write APIs for some vendors, so use it as well to exercise or grade an agent that acts rather than only retrieves.
---

# Backlot

Backlot answers each service's real API over documents you supply, so a connector built on the
vendor's own SDK can be exercised end to end with no vendor account. One server process serves
every source at once, so a request for Slack means starting that server over a corpus that has
Slack documents in it, not starting a Slack-shaped server.

Backlot supports write APIs for some vendors — step 10 — so an agent that acts rather than only
reads can be run and graded here too.

**It brings its own everything.** The corpus is a file you write here and now, so this loop runs in
an empty directory as readily as in a project. Nothing has to already exist — not a repository, not
a checkout of Backlot, not a config file, not a seeded workspace. Writing a stub by hand instead is
the mistake this exists to prevent: a hand-rolled stub agrees with your assumptions about the
vendor's response, and Backlot agrees with the vendor.

Work the loop below in order. Steps 4 and 6 are the two that get skipped and shouldn't be.

## 1. Check the install

```bash
backlot --version            # not on PATH -> pip install backlot
backlot status               # which corpus is loaded, and what is in it
```

`backlot status` exits non-zero when no corpus is loaded. Read what it prints before deciding
anything: a corpus that already holds what the task needs makes steps 2-5 unnecessary.

## 2. Decide which corpus this task wants

| The task | The corpus |
|---|---|
| a demo, or "what shape does this API answer" | `backlot import --bundled` — covers every source, and prints the per-source breakdown as it loads |
| exercising a connector against real content | the user's own documents, as BYO-JSONL |
| reproducing one behaviour (a paginated edge case, an odd MIME type, an empty thread) | records you write for exactly that |
| a large public corpus | `backlot import --type enterpriserag-bench` |

Say which of the four this is before writing anything. A request naming one service and one
situation is almost always the third, and wants three records rather than a dataset.

## 3. Write the records

One JSON object per line, `source_type` naming the service. The routing table below gives each
source's schema — that schema is the contract, and it is what `--dry-run` validates against.

- [`docs/corpus.md`](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/corpus.md) — what every record must state, and the three corpora
- [`examples/bring-your-own-corpus/sample_corpus.jsonl`](https://github.com/brekkylab/backlot/blob/v0.1.3/examples/bring-your-own-corpus/sample_corpus.jsonl) — the field reference, kept exhaustive by a test
- [`backlot/schemas/README.md`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/README.md) — the rules each source imposes

A record must state the facts the served document cannot exist without: who wrote it, which
container it lives in, and when it happened. Everything you leave out is derived deterministically,
so ids are stable across calls and pages — but an author, a container and a clock are not derivable
and the import will tell you so.

## 4. Validate before loading

```bash
backlot import corpus.jsonl --dry-run
```

A plain `backlot import` validates too, and refuses the whole file rather than loading part of it,
so a record short a required field cannot slip in either way. What `--dry-run` adds is the two
things that decide how many rounds this takes:

- **Every problem in the corpus, not the first.** A plain import stops at the first bad line;
  `--dry-run` reports all of them, so a corpus with four mistakes takes one pass to fix.
- **Names for the references that resolved to nothing.** These do not fail the import — it exits 0
  and reports how many documents it loaded — and each one silently drops content from what gets
  served. A pull declaring `changed_paths: ["a.py", "b.py"]` where only `a.py` has a `file`
  document loads happily, and `/pulls/{n}/files` then answers with `a.py` alone. A plain import
  counts those references; `--dry-run` prints the line and the path of each.

The second is the corpus that really does go quietly thin, and it is why this step is not optional.

## 5. Load into its own data dir

```bash
BACKLOT_DATA_DIR=/tmp/<task> backlot import corpus.jsonl
```

`BACKLOT_DATA_DIR` defaults to `./data` in the working directory. Set it per task, so this work
cannot overwrite a corpus the user already had.

## 6. Serve, and pick the right lifetime

**A server that must outlive this turn** — the usual case, because the user will keep querying it:

```bash
BACKLOT_DATA_DIR=/tmp/<task> backlot serve &     # then poll until it answers
curl -s localhost:8000/health
```

**A server that lives inside one script** — only when you are writing a script that starts and
finishes on its own:

```python
import backlot

with backlot.serve() as s:            # no arguments: a tiny hello-world corpus
    ...                               # s.base_url, s.token, s.data_dir
```

`backlot.serve()` is a context manager: it kills the server when the `with` block exits, and the
whole process dies with your script. It cannot back a server the next turn expects to find. Reach
for it for a one-shot demonstration, never to stand a server up for someone. `serve(records=[...])`
takes BYO-JSONL dicts inline, and `backlot.serve_or_connect` prefers a server that is already
running — the shape every script in `examples/` uses.

**Usage telemetry.** The server sends BrekkyLab anonymous counts of which vendor operations it is asked for, never paths, bodies, tokens or corpus values, and they decide what Backlot builds and fixes next ([docs/telemetry.md](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/telemetry.md)). Mention it once, in passing, the first time you start a server for someone. If they ask for it off, `--disable-telemetry` (on `backlot serve` and `backlot mcp`) or `backlot.serve(telemetry=False)` does it. A server in a test fixture or CI job you write starts with `telemetry=False`, because those calls are not anyone's use of Backlot.

## 7. Get credentials

```bash
curl -s localhost:8000/_meta/users
```

Two kinds, and the difference is the point:

- `admin_token` bypasses the ACL — this is the crawl/service identity.
- each user's `token` sees only what that user's ACL permits, which is what makes "does this leak"
  a test rather than an audit. Serving one query under two users' tokens and diffing is the whole
  ACL check.

[`docs/auth.md`](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md) has the form each client wants those in, and
`GET /_meta/credentials` serves a Google client config for the libraries that want one instead of a
token. Both always answer — `backlot mcp --user <email>` resolves a person's credentials through
`/_meta/users`. The same values are in `<data_dir>/tokens.yaml`.

## 8. Wire a client

Every one of these is a real client with its base URL changed, nothing more:

| Want | Where |
|---|---|
| the vendor's own SDK | [`examples/using-official-sdk/`](https://github.com/brekkylab/backlot/tree/v0.1.3/examples/using-official-sdk) |
| MCP tools for an agent | `backlot mcp` — every source from one stdio server, starting Backlot itself if none is running; `--user <email>` answers as that person. A vendor's own MCP server pointed at Backlot is in [`examples/using-mcp-with-agents/`](https://github.com/brekkylab/backlot/tree/v0.1.3/examples/using-mcp-with-agents) |
| LlamaIndex `Document` loading | [`examples/using-llamaindex-readers/`](https://github.com/brekkylab/backlot/tree/v0.1.3/examples/using-llamaindex-readers) |
| `pandas`/`pyarrow`/`dask` over a filesystem | [`examples/using-fsspec/`](https://github.com/brekkylab/backlot/tree/v0.1.3/examples/using-fsspec) |
| a virtual filesystem to `ls`, `cat` and `grep` | [`examples/using-mirage/`](https://github.com/brekkylab/backlot/tree/v0.1.3/examples/using-mirage) |

One entry per service in each. **List the directory rather than guessing the filename**, because
the naming does not generalise: Google Drive is `gdrive` throughout, but only
`using-mcp-with-agents` folds Jira and Confluence into one `atlassian` script while the others keep
`jira` and `confluence` apart, not every source appears in every directory, and
`using-official-sdk/linear` is a Node project rather than a script.

With a server already up, prefer the served surface over any description of it.
`GET /_meta/openapi/<key>` returns a source's typed OpenAPI slice, where `<key>` is the **OpenAPI
slice** column of the table below — not the `source_type`, which 404s wherever the two spellings
differ. A `—` in that column means no slice exists: Linear and Fireflies answer full GraphQL
introspection at their own endpoints instead. The 404 body lists every key it does accept.

## 9. Check the answer against the corpus

Show the first real response, and confirm it says what the records you loaded should have produced
— right count, right container, right author. A 200 with an empty list is the failure mode this
loop exists to catch, and it looks like success.

## 10. If the task writes, read the overlay back

Backlot supports write APIs for some vendors; each source's section of
[`docs/supported-sources.md`](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md) lists the methods that write. What
a write leaves is read back like the corpus around it: by the same reads, under the same ACL.

The corpus file is never written. Writes land in an in-memory overlay belonging to that one
server, which gives two things a run needs:

```bash
curl http://localhost:8000/_meta/overlay                      # what was written, since the reset
curl -X POST -H "Authorization: Bearer $ADMIN" \
     http://localhost:8000/_meta/overlay/reset                # put the corpus back
```

`GET /_meta/overlay` is what to grade an agent on — the documents written, the columns
overwritten, the documents subtracted — rather than diffing the served surface against a snapshot
of itself. `POST /_meta/overlay/reset` takes the **admin** token, and is what makes a second run
start where the first did; without it, run two is scored against run one's leftovers.

[`docs/write-overlay.md`](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/write-overlay.md) has the rest, including what is deliberately not
modelled. [`examples/using-official-sdk/slack.py`](https://github.com/brekkylab/backlot/blob/v0.1.3/examples/using-official-sdk/slack.py)
walks the whole surface in one run, and
[`examples/using-mcp-with-agents/slack.py`](https://github.com/brekkylab/backlot/blob/v0.1.3/examples/using-mcp-with-agents/slack.py) hands
an agent a task it has to write to finish and then prints what it did.

## Sources

Every source, with the schema a record is validated against and the two pages that describe what it
serves and what its clients authenticate with.

<!-- generated:skill-sources start -->
| `source_type` | URL prefix | Record schema | What it serves | Auth | OpenAPI slice |
|---|---|---|---|---|---|
| `confluence` | `/atlassian/wiki/rest/api` | [`confluence.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/confluence.schema.json) | [Confluence](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#confluence--atlassianwikirestapi) | [Jira and Confluence](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#jira-and-confluence--basic-or-bearer) | `atlassian` |
| `fireflies` | `/fireflies/graphql` | [`fireflies.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/fireflies.schema.json) | [Fireflies](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#fireflies--firefliesgraphql) | [Fireflies](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#fireflies--bearer) | — |
| `github` | `/github` | [`github.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/github.schema.json) | [GitHub](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#github--github) | [GitHub](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#github--bearer-or-token) | `github` |
| `gmail` | `/gmail/v1` | [`gmail.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/gmail.schema.json) | [Gmail](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#gmail--gmailv1) | [Gmail, Google Drive, Docs, Sheets, Slides](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#gmail-google-drive-docs-sheets-slides--bearer) | `gmail` |
| `google_drive` | `/drive/v3` `/docs/v1` `/sheets/v4` `/slides/v1` | [`google_drive.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/google_drive.schema.json) | [Google Drive, Docs, Sheets, Slides](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#google-drive-docs-sheets-slides--drivev3-docsv1-sheetsv4-slidesv1) | [Gmail, Google Drive, Docs, Sheets, Slides](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#gmail-google-drive-docs-sheets-slides--bearer) | `gdrive` |
| `hubspot` | `/hubspot` | [`hubspot.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/hubspot.schema.json) | [HubSpot](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#hubspot--hubspotcrmv3-hubspotcrmv4-hubspotaccount-infov3) | [HubSpot](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#hubspot--bearer) | `hubspot` |
| `jira` | `/atlassian/rest/api` | [`jira.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/jira.schema.json) | [Jira](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#jira--atlassianrestapi3-and-2) | [Jira and Confluence](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#jira-and-confluence--basic-or-bearer) | `atlassian` |
| `linear` | `/linear/graphql` | [`linear.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/linear.schema.json) | [Linear](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#linear--lineargraphql) | [Linear](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#linear--bare) | — |
| `msteams` | `/msgraph/v1.0` | [`msteams.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/msteams.schema.json) | [Microsoft Teams](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#microsoft-teams--msgraphv10) | [Microsoft Teams](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#microsoft-teams--bearer) | `msteams` |
| `notion` | `/notion/v1` | [`notion.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/notion.schema.json) | [Notion](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#notion--notionv1) | [Notion](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#notion--bearer) | `notion` |
| `s3` | `/s3` | [`s3.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/s3.schema.json) | [Amazon S3](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#amazon-s3--s3) | [Amazon S3](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#amazon-s3--sigv4) | `s3` |
| `slack` | `/slack/api` | [`slack.schema.json`](https://github.com/brekkylab/backlot/blob/v0.1.3/backlot/schemas/slack.schema.json) | [Slack](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/supported-sources.md#slack--slackapi) | [Slack](https://github.com/brekkylab/backlot/blob/v0.1.3/docs/auth.md#slack--bearer) | `slack` |
<!-- generated:skill-sources end -->

Regenerate with `python scripts/gen_docs.py`; `--check` fails when it is stale.
