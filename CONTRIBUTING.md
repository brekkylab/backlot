# Contributing

Thanks for your interest in improving **Backlot**! Its essence is to serve each vendor's
**API** — Slack, Gmail, Google Drive, Microsoft Teams, GitHub, Jira, Confluence, Notion,
Amazon S3, HubSpot, Linear, Fireflies — with the **smallest possible gap** from the real thing, so clients
built against the real APIs work unchanged against Backlot. The corpus is yours to supply;
EnterpriseRAG-Bench is just one dataset you can load into that surface. Contributions that shrink
the gap between Backlot and the real APIs — request/response shapes, status codes, pagination,
error formats — are especially welcome.

## Development setup

Requires Python **3.11+**.

```bash
git clone https://github.com/brekkylab/backlot.git
cd backlot

uv venv && source .venv/bin/activate     # or: python -m venv .venv && source .venv/bin/activate
uv pip install -e ".[dev]"               # or: pip install -e ".[dev]"
```

That puts the `backlot` command on PATH. The server needs no API keys, but it does need a
corpus — the bundled hello-world one covers every source and is enough to get a
live server:

```bash
backlot import backlot/data/hello.jsonl   # -> data/db.sqlite + data/tokens.yaml
backlot serve                             # serves on http://127.0.0.1:8000
curl -s localhost:8000/health
```

For a real corpus use `backlot import --type enterpriserag-bench` (the bench) or
`backlot import mycorpus.jsonl` (your own) — see the README.

Every command and every option lives in `backlot/cli.py`, declared as Typer parameters; the
importers expose a plain `run(**kwargs)` and parse nothing. So `backlot import --help` is the
complete list, and adding a flag means touching one file. `python -m backlot.importer.{byo,erb}`
still work — they re-enter the same CLI, so they cannot take a different set.

## Terminology

Two words, and they are not interchangeable:

- **source** — one of the things Backlot serves: `slack`, `gmail`, `jira`, … This is the codebase's
  own word for it (`source_type` on every record, `store.SOURCE_TABLE`, `/_meta/openapi/<source>`),
  so use it for anything on our side of the line: a corpus record, a router, a table, an example
  script, a test file.
- **vendor** — the real company whose API a source imitates, and the artifacts that belong to them:
  a *vendor SDK*, a *vendor MCP server*, "the real vendor APIs", "per-vendor page caps". Never a
  synonym for source — "the real source API" would name the wrong owner.

## Running tests and lint

```bash
pytest                    # unit + HTTP endpoint tests; needs no data and no network
pytest -rs                # the same, and it names every test that skipped, with the reason
PYTHONWARNDEFAULTENCODING=1 pytest   # as CI runs it: an open() without encoding= fails its test
ruff check . && ruff format --check .    # both gate CI; ruff comes from the `dev` extra
ruff check --preview --select PLW1514 .  # an open() without encoding=, a preview rule CI runs alone
python scripts/prose_check.py   # issue numbers and re-dated measurements in new comments
```

Everything that runs on a `dev` install must pass for every change, and it needs no data and no
network: the unit half covers synth, pagination, ACL, the schemas and the importer parsers, and the
endpoint half covers full-crawl completeness, content round-trip and ACL enforcement. Tests that
drive something outside the package **self-skip** when what they need is absent, so a `dev`-only run
is quietly narrower than the suite — four of those gates sit at module level and take the whole
file with them:

| Needs | Sits out without it |
|---|---|
| `.[official-sdk]` — the vendor SDKs | all of `tests/test_sdk.py` and all of `tests/test_s3.py`, plus the `googleapiclient` tests in `tests/test_integrations.py` |
| `.[llamaindex]` — the official readers | all of `tests/test_llamaindex.py`, plus the reader tests in `tests/test_integrations.py` |
| `llama-index-readers-hubspot`, which no extra carries | the HubSpot reader test in `tests/test_llamaindex.py` |
| `.[mcp]` | all of `tests/test_mcp.py` |
| `.[mirage]` | the shim tests in `tests/test_integrations.py` |
| `.[fsspec]` — `fsspec` and `gdrive-fsspec` | the Google Drive and GitHub filesystem tests in `tests/test_integrations.py` |
| `.[eval]` — `slack_sdk` and `boto3` | all of `tests/test_deterministic_rag_eval.py` |
| Docker, `npx`, `uvx` | one `tests/test_mcp.py` test each — the Atlassian, Notion and AWS MCP servers |
| `git` | the tests in `tests/test_github.py` that build a real repo, and the one in `tests/test_prose_check.py` |

Install with `uv sync --all-extras --locked` — the same command CI runs, and the one to use rather
than pip, whose resolver cannot solve this dependency graph. It installs every extra above, so
`-rs` confirms nothing you meant to run skipped. The HubSpot reader is the one addition: it pins
`hubspot-api-client<9` against the `>=12` that `examples` needs — over-restrictive rather than a
real incompatibility, so it goes in past its own dependencies, at the version CI installs.

```bash
uv sync --all-extras --locked
uv pip install --no-deps "llama-index-readers-hubspot<0.6"
```

(`.[all]` names the same set for anyone installing Backlot from PyPI rather than a checkout.)

CI runs the suite, ruff, and the Linear example on every push to `main` and every pull request (see
`.github/workflows/ci.yml`), and runs `scripts/linear_sdk_fragments.py` over the `@linear/sdk` that
example pins. Its `eval` job runs `examples/deterministic-rag-eval/` and that example's tests on a
`dev` and `eval` install alone. On a pull request it also runs `scripts/prose_check.py`, whose
findings show as warnings on the lines they name and do not fail the run. CI's `test` jobs set
`BACKLOT_TEST_REQUIRE_DOCKER=1`, under which the Atlassian MCP test fails where a local run without
Docker skips it (`_require_linux_docker` in `tests/test_mcp.py`).

Windows, where the default text encoding is the locale's code page (cp1252 on `windows-latest`)
rather than UTF-8, has its own workflow (`.github/workflows/windows.yml`). It runs on a pull request
once a maintainer adds the `windows` label, or without it when the pull request changes a script in
`scripts/` that a test file names: the README's first command, the test files that read and write
Backlot's own files, the test files that name a script the pull request changes and the test files
it changes that name a script, and the tests marked `windows` or xfail. On `main` it runs the whole
suite of a `dev` and `mcp` install once a day. A test that fails on Windows for a known,
deterministic reason is marked `xfail(strict=True)` there and `windows`, so the pull request that
fixes it removes the first mark and that run keeps the test.

Every file Backlot ships, writes and reads back is UTF-8, so a text file (and a text-mode subprocess
pipe, with `PYTHONIOENCODING=utf-8` for a Python child) is always opened with `encoding="utf-8"`.
Ruff (`PLW1514`) and the suite run as CI runs it, under `PYTHONWARNDEFAULTENCODING=1` (an
`EncodingWarning` is then an error), refuse one opened without it.

A test that expects a path in a script's output builds it from a `Path` rather than joining its
parts with `/`, since Windows spells a path with backslashes. A pull request that changes such a
test and no script runs on Windows only with the label.

### Testing the agent skill

The repository is its own plugin marketplace, so a working tree can be installed as one. Point the
harness at a **git URL with your branch as the fragment**, not at the checkout's path:

```bash
claude plugin marketplace add "https://github.com/brekkylab/backlot.git#<branch>"
claude plugin install backlot@brekkylab
```

A directory source is copied verbatim, gitignored files included, which pulls your `.venv` into
`~/.claude/plugins/cache/` and costs hundreds of megabytes. Cloning a ref takes the tracked tree
alone, a few megabytes, and is what a user installing from `main` gets. Remove both the plugin and
the marketplace when you are done — uninstalling leaves the cache directory behind.

## Pull requests

1. Fork and create a topic branch off `main`.
2. Keep changes focused; one logical change per PR.
3. Add or update tests — a bug fix should come with a test that fails without it. A new assertion
   on a state an existing test already sets up goes into that test, and a new test function is for
   a state no existing test sets up. A new case for a request an existing test already sends is
   another row of that test's table, and a test that sends a single request becomes a table with
   that request as its first row: one test that sends every row, records each answer and compares
   them all with the expected answers once, after the loop, rather than a `parametrize` case per
   row. Two new tests that differ only by their input, such as a refused request and the one that
   succeeds on the same URL, are one table of that shape. A case that proves which principal may
   read something stays a parametrized case of its own.
4. Make sure `pytest` and `ruff check . && ruff format --check .` pass locally before opening the
   PR, since CI's first run on your first pull request waits for a maintainer to approve it.
5. Title the PR with one sentence saying what Backlot does once it is merged. A PR that closes a
   `fidelity` issue starts with that issue's `<source>:` prefix, as in
   `gmail: threads.get rejects a reply's message id instead of serving a one-message thread`. The
   issue number goes in the description as `Closes #N`, and the title takes no `fix:`-style prefix.
6. Fill in the pull request template: its three headings and three checkboxes, with what changed,
   the measurement that says it is right, and the test output — describing the finished state rather
   than the rounds of work behind it. `gh pr create --body` does not load the template, so start the
   description from [`.github/pull_request_template.md`](.github/pull_request_template.md).
7. Until one of your PRs here is merged, have one open at a time, a draft included; after that, up
   to three. Each open PR takes the issue it closes and waits on the same reviewers as the others.
   Open it ready for review: drafts are not reviewed, and a draft left for seven days is closed.
8. From a fork, keep "Allow edits and access to secrets by maintainers" checked. A merge needs the
   latest `main` in the branch, and with the box checked a maintainer can bring it up to date for
   you. If you would rather not, for example because your fork holds secrets, leave it unchecked and
   merge `main` in yourself each time it moves before your PR is merged. A fork an organization owns
   has no such box, so its branch is yours to update too.

A PR opened past the limit in 7 is closed, and so is one that closes an issue an open PR opened
before it already closes. A title or description that does not follow 5 and 6 does not hold up the
review: a maintainer points it out and may correct the title when merging. An unchecked box in 8
does not hold it up either; a comment on the PR points it out.

A Claude Code routine also opens pull requests here, for issues a maintainer labels `agent`. How to
drive it, stop it and recreate it is in [`docs/loop.md`](docs/loop.md).

## Adding or changing API behavior

The whole point of this project is **fidelity to the real APIs**, so:

- When you add or change an endpoint, mirror the real service's request/response shape,
  status codes, pagination, and error format as closely as practical.
- Response shapes are pinned by each route's `response_model` and by the endpoint tests — not by
  [`backlot/schemas/`](backlot/schemas/), which is the **ingest** contract (the BYO-JSONL record a
  corpus may carry). Touch a schema when you change what a corpus can express, and a
  `response_model` when you change what a client receives.
- A divergence from the real API is a bug, even when Backlot's answer is reasonable. Measure
  against the real service where you can, and record the measurement in the comment beside the fix —
  several of them exist precisely because someone diffed the two side by side.
- ACL scoping is enforced per bearer token (the admin token bypasses). New endpoints that
  expose corpus content must respect the same ACL rules — add a test proving an
  ACL-restricted item is readable by the admin token and blocked for a scoped user token.

### Adding a source

A new source is a new `backlot/schemas/<source_type>.schema.json`. That file alone makes
`<source_type>` something the importer accepts, so `tests/test_docs.py` fails until the docs catch
up. To get it green:

1. add the source to `SOURCES` in [`scripts/gen_docs.py`](scripts/gen_docs.py) — display name and
   URL prefixes;
2. run `python scripts/gen_docs.py` to rewrite the generated table;
3. add its subsection to [`docs/supported-sources.md`](docs/supported-sources.md) — a table of the
   endpoints it serves, and the fidelity notes under it.

The `README.md` needs no change — it names no source count and lists no sources, by design, so it
does not go stale when this list grows.

## Reporting bugs & requesting features

Open an issue at https://github.com/brekkylab/backlot/issues. The **fidelity gap** template
is the one most issues here want: the endpoint, the request you made, what Backlot served, what
the real API served, and how you measured the difference.

## Code of Conduct

Taking part in this project means following our [Code of Conduct](CODE_OF_CONDUCT.md).

## License

By contributing, you agree that your contributions are licensed under the [Apache License, Version
2.0](LICENSE).
