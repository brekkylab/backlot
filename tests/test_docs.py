"""Guards on the repo's own documentation: link integrity, generated-block freshness, coverage.

The endpoint/corpus/auth/config reference lives under docs/ rather than in README.md, which means
the README now carries a table of relative links. A moved or renamed page turns those into 404s
that no other test notices, so the link check below runs over every markdown file in the repo, not
just the README.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from backlot.validation import SERVICE_SCHEMAS
from tests._helpers import python_child_env

REPO = Path(__file__).resolve().parent.parent

# Markdown inline links and images: [text](target) / ![alt](target). Reference-style links and
# bare autolinks are deliberately not matched — this repo uses neither.
_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)")

# Targets the filesystem cannot answer for.
_EXTERNAL = ("http://", "https://", "mailto:", "#")


def _markdown_files() -> list[Path]:
    """Every markdown file in the repo, minus vendored/generated/ignored trees."""
    skip = {".venv", ".git", "node_modules", "experiments", "dist", "build", "superpowers"}
    return sorted(
        p for p in REPO.rglob("*.md") if not any(part in skip for part in p.relative_to(REPO).parts)
    )


def _relative_targets(md: Path) -> list[tuple[int, str]]:
    """(line number, target) for every link in `md` that should resolve on disk."""
    out = []
    for lineno, line in enumerate(md.read_text(encoding="utf-8").splitlines(), start=1):
        for target in _LINK_RE.findall(line):
            if target.startswith(_EXTERNAL):
                continue
            out.append((lineno, target.split("#", 1)[0]))
    return out


def test_every_relative_link_resolves():
    broken = []
    for md in _markdown_files():
        for lineno, target in _relative_targets(md):
            if not target:  # a pure "#anchor" link, already stripped
                continue
            if not (md.parent / target).exists():
                broken.append(f"{md.relative_to(REPO)}:{lineno} -> {target}")
    assert not broken, "relative links that resolve to nothing:\n  " + "\n  ".join(broken)


# The README is the project's landing page, not its manual: the endpoint, corpus, auth and config
# reference all live under docs/. 180 is a ceiling on a ~140-line target — if a change needs more
# room, the content belongs in docs/ instead.
_README_MAX_LINES = 180

# A count OF THE SOURCES, in prose: a number against `sources`, `services`, `APIs`, `integrations`
# or `vendors`. It goes stale the next time a source is added, and the generated inventory in
# docs/supported-sources.md already carries the real one. No example of one here: this file is
# scanned like any other, and an example would be a count.
_COUNT_RE = re.compile(
    r"\b(?:eleven|twelve|thirteen|fourteen|fifteen|\d{1,2})\s+"
    r"(?:enterprise\s+)?(?:SaaS\s+)?(?:sources|services|APIs|integrations|vendors)\b",
    re.I,
)


def _scanned_files(*suffixes: str):
    """Every file in the repo with one of these suffixes, generated and vendored trees dropped."""
    for path in sorted(p for suffix in suffixes for p in REPO.rglob(f"*{suffix}")):
        # Filtered on the path RELATIVE to the repo, never the absolute one: a checkout can itself
        # live under a directory this list names — a git worktree under `.claude/worktrees/` does —
        # and matching against the absolute parts then skips every file in the repo, passing the
        # caller by finding nothing. It did.
        rel = path.relative_to(REPO)
        if {".git", ".venv", ".pytest_cache", ".claude", "node_modules"} & set(rel.parts):
            continue
        yield path, rel


def test_readme_stays_short():
    lines = (REPO / "README.md").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= _README_MAX_LINES, (
        f"README.md is {len(lines)} lines (max {_README_MAX_LINES}) — move reference content into "
        "docs/ rather than raising this limit"
    )


def test_no_prose_states_the_source_count():
    """Name a few sources and say "and more"; docs/supported-sources.md carries the generated list.

    Not the README alone. The count belongs to whatever describes the project, and a manifest a
    plugin catalog renders describes it to more readers than the README reaches.
    """
    offenders = []
    for path, rel in _scanned_files(".md", ".py", ".json", ".toml"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for match in _COUNT_RE.finditer(line):
                offenders.append(f"{rel}:{lineno}: {match.group(0)!r}")
    assert not offenders, (
        "these state a source count, which goes stale the next time a source is added — name a few "
        'sources and say "and more":\n  ' + "\n  ".join(offenders)
    )


# A count OF THE BUNDLED CORPUS, in prose: a number against `records` or `documents`, and against
# `rows` or `lines` too, because the offending sentences were written every one of those ways. No
# example of one here: this file is scanned like any other, and an example would be a count.
_CORPUS_COUNT_RE = re.compile(
    r"\b(\d[\d,]*)\s+(?:source\s+)?(?:records?|documents?|rows?|lines?)\b", re.I
)
# The line has to be ABOUT the bundled corpus for a number on it to be one of its counts. Without
# this, `examples/import-enterpriserag-bench/README.md`'s "511,962 documents" — the size of an
# external dataset, which this repo does not control and cannot restate — reads as an offence.
_BUNDLED_RE = re.compile(r"--bundled|hello\.jsonl|hello-world|bundled corpus|demo corpus", re.I)


def test_no_prose_states_the_bundled_corpus_size():
    """`hello.jsonl` grows whenever a source or a behaviour needs a record, and every number
    written about it goes stale on that commit — as the three that existed did on the commit that
    added a repo record to it.

    Two ways a line is caught, because a count goes stale in two directions. A line that NAMES the
    corpus may not put a number next to `records`/`documents` at all, whatever the number. And any
    line may not state today's count, even without naming the corpus — which is what makes this
    fire when the number is written, at the one moment it is still correct, rather than at some
    later commit when it is not.

    What to write instead is what `docs/corpus.md` already writes: "covers every source", and
    `backlot import` prints the per-source breakdown as it loads. `/health` reports both totals for
    a corpus that is actually loaded — `source_documents` offered, `documents` served.
    """
    corpus = REPO / "backlot" / "data" / "hello.jsonl"
    records = str(
        sum(1 for line in corpus.read_text(encoding="utf-8").splitlines() if line.strip())
    )
    offenders = []
    # `.py` as well as `.md`: the count this test was written for lived in three places, and the
    # third was `backlot/server.py`'s module docstring, which a markdown-only sweep walked past.
    # A docstring describing the corpus is documentation wherever it is stored.
    for path, rel in _scanned_files(".md", ".py"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for match in _CORPUS_COUNT_RE.finditer(line):
                if _BUNDLED_RE.search(line) or match.group(1).replace(",", "") == records:
                    offenders.append(f"{rel}:{lineno}: {match.group(0)!r}")
    assert not offenders, (
        "these state the bundled corpus's size, which goes stale the next time a record is added "
        "to backlot/data/hello.jsonl:\n  " + "\n  ".join(offenders)
    )


# An Atlassian Cloud site's own hostname: a Jira or Confluence call made with an API token goes to
# it, so it is the tenant name a measurement comment ends up carrying. Two are nobody's tenant and
# stay: Atlassian's public ecosystem.atlassian.net, which any reader can call, and
# backlot.atlassian.net, the fake host `examples/using-mcp-with-agents/atlassian.py` maps to a
# Backlot server.
_ATLASSIAN_SITE_RE = re.compile(r"\b([a-z0-9][a-z0-9-]*)\.atlassian\.net\b", re.I)
_NOT_A_TENANT = frozenset({"ecosystem", "backlot"})


def test_no_prose_names_the_site_a_measurement_was_taken_on():
    """`.json` as well, because a fidelity baseline's `note` records a measurement too."""
    offenders = []
    for path, rel in _scanned_files(".md", ".py", ".json"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for match in _ATLASSIAN_SITE_RE.finditer(line):
                if match.group(1).lower() not in _NOT_A_TENANT:
                    offenders.append(f"{rel}:{lineno}: {match.group(0)!r}")
    assert not offenders, (
        "these name the Atlassian site a measurement was taken on — name the product and the date "
        "instead, and describe the site's setup where it decides the answer:\n  "
        + "\n  ".join(offenders)
    )


def test_generated_docs_are_current():
    """`scripts/gen_docs.py --check` is the single gate on docs/supported-sources.md going stale.

    Run as a subprocess rather than imported: scripts/ is not a package (it is excluded from the
    wheel by [tool.setuptools.packages.find]), and reaching it would mean bending sys.path to pull
    build tooling into the test process.
    """
    proc = subprocess.run(
        [sys.executable, "scripts/gen_docs.py", "--check"],
        cwd=REPO,
        # The child process is outside pyproject.toml's EncodingWarning filter, so it gets a
        # stricter form of the rule by hand: under PYTHONWARNDEFAULTENCODING=1 any EncodingWarning
        # in it, a dependency's included, ends it.
        env=python_child_env(PYTHONWARNINGS="error::EncodingWarning"),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, f"{proc.stdout}{proc.stderr}\nrun: python scripts/gen_docs.py"


def test_gen_docs_renders_from_its_own_tree(tmp_path):
    """`scripts/gen_docs.py` imports the backlot beside it, not the one a bare import would find.

    The guard at the top of the script says why a bare import would land elsewhere. Here the
    elsewhere is a copy of this tree's package with one schema description changed, placed where a
    bare import finds it first; the check must pass regardless, because the script must never have
    looked there.

    PYTHONPATH stands in for the editable install: both shapes setuptools gives one (a meta-path
    finder behind PathFinder, or a `.pth` entry after site-packages) answer only after every earlier
    sys.path entry, so sys.path[0] beats them the way it beats PYTHONPATH.
    """
    shadow = tmp_path / "shadow"
    shutil.copytree(
        REPO / "backlot", shadow / "backlot", ignore=shutil.ignore_patterns("__pycache__")
    )
    schema_file = shadow / "backlot" / "schemas" / "slack.schema.json"
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    schema["description"] = "A record from the shadow tree. " + schema["description"]
    schema_file.write_text(json.dumps(schema), encoding="utf-8")
    env = python_child_env(PYTHONPATH=str(shadow))

    # The control: under this environment a bare import does get the shadow, and the shadow's slack
    # schema is the changed one, whose first sentence is what the docs table's last column holds.
    # Without it, the assertion below would also pass in an environment where PYTHONPATH had no
    # effect.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import backlot.validation as v; print(v.SERVICE_SCHEMAS['slack']['description'])",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert probe.stdout.startswith("A record from the shadow tree."), (
        f"{probe.stdout}{probe.stderr}"
    )

    proc = subprocess.run(
        [sys.executable, "scripts/gen_docs.py", "--check"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, (
        "scripts/gen_docs.py --check failed with the shadow tree first on PYTHONPATH. If "
        "test_generated_docs_are_current fails too, the docs are stale and this is that failure "
        f"again; if it passes, the script rendered from the shadow rather than {REPO}, or did not "
        f"get as far as rendering:\n{proc.stdout}{proc.stderr}"
    )


def test_every_source_type_is_documented():
    """Adding a schema file without documenting the source must fail here.

    A new backlot/schemas/<x>.schema.json makes <x> a source_type the importer accepts, and docs
    that silently omit it start lying. The endpoint reference is the one place the full list lives,
    so it is the one place that has to stay honest.
    """
    doc = (REPO / "docs" / "supported-sources.md").read_text(encoding="utf-8")
    missing = [st for st in sorted(SERVICE_SCHEMAS) if f"`{st}`" not in doc]
    assert not missing, f"source_types with no row in docs/supported-sources.md: {missing}"


def test_documented_graphql_paths_are_mounted(client):
    """The GraphQL sources are the one part of the table `/openapi.json` cannot vouch for.

    Linear and Fireflies register their single POST with ``include_in_schema=False``, so they never
    appear in the spec that scripts/gen_docs.py checks the REST prefixes against. Read the paths
    back out of the generated table and call them: a documented path that 404s is a lie, whichever
    side of it moved.
    """
    doc = (REPO / "docs" / "supported-sources.md").read_text(encoding="utf-8")
    paths = re.findall(r"^\| `\w+` \|[^|]*\| `(/\S*/graphql)` \|", doc, re.M)
    assert paths, "the generated table lists no GraphQL path — did the table's shape change?"

    for path in paths:
        # Unauthenticated, with no query: any status but 404 proves the route is mounted, which is
        # all this asserts. Auth and query behaviour are tested in test_linear.py/test_fireflies.py.
        assert client.post(path, json={}).status_code != 404, (
            f"{path} is documented but not mounted"
        )


def test_configuration_page_names_exactly_the_settings():
    """`docs/configuration.md` claims to be all of them, so it has to be.

    Nothing else compares that page to `Settings`, which is how a removed setting can leave a row
    behind and how the count in its opening sentence can go stale. Both are asserted: the names,
    and the number the prose promises."""
    from backlot.config import Settings

    page = (REPO / "docs" / "configuration.md").read_text(encoding="utf-8")
    # A setting read under a name of its own (`DO_NOT_TRACK`) is listed by that name.
    expected = {
        field.validation_alias or f"BACKLOT_{name.upper()}"
        for name, field in Settings.model_fields.items()
    }
    named = set(re.findall(r"BACKLOT_[A-Z0-9_]+", page)) | {n for n in expected if n in page}
    assert named == expected
    rows = re.findall(r"^\| `([A-Z0-9_]+)`", page, re.M)
    assert sorted(rows) == sorted(expected)
    stated = re.search(r"There are (\w+), and this page is all of them", page)
    assert stated, "the page no longer says how many settings there are"
    words = (
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen"
        " fifteen sixteen seventeen eighteen nineteen twenty"
    ).split()
    assert stated.group(1) == words[len(expected)], stated.group(1)


def test_env_example_names_only_real_settings():
    """`.env.example` may leave a setting out — it is a starting point, not the reference — but a
    name it lists that `Settings` does not have is a leftover, and a reader who copies the file
    gets a var the server ignores."""
    from backlot.config import Settings

    listed = set(
        re.findall(r"BACKLOT_[A-Z0-9_]+", (REPO / ".env.example").read_text(encoding="utf-8"))
    )
    real = {f"BACKLOT_{name.upper()}" for name in Settings.model_fields}
    assert listed <= real, sorted(listed - real)


# The agent loop is four files the routine on claude.ai reads from the checkout, plus the page
# that tells a maintainer how to drive it. A routine that finds no skill runs its one-paragraph
# prompt with no procedure, and a reviewer file without frontmatter is not an agent at all — both
# fail silently on the routine's side, so their presence is pinned here.
_LOOP_FILES = (
    (
        ".claude/agents/behaviour-reviewer.md",
        ("---\nname: behaviour-reviewer\n", "description:", "disallowedTools:"),
    ),
    (
        ".claude/agents/prose-reviewer.md",
        ("---\nname: prose-reviewer\n", "description:", "disallowedTools:"),
    ),
    (
        ".claude/skills/backlot-loop/SKILL.md",
        (
            "---\nname: backlot-loop\n",
            "description:",
            "allowed-tools:",
            "## Rehearsal",
        ),
    ),
    (
        ".claude/agents/invariance-reviewer.md",
        ("---\nname: invariance-reviewer\n", "description:", "disallowedTools:"),
    ),
    (
        ".claude/skills/backlot-debloat/SKILL.md",
        (
            "---\nname: backlot-debloat\n",
            "description:",
            "allowed-tools:",
            "## Rehearsal",
            "scripts/invariance.py",
        ),
    ),
    (
        ".github/workflows/loop-doorbell.yml",
        (
            "issues:",
            "issue_comment:",
            "LOOP_FIRE_URL",
            "LOOP_FIRE_TOKEN",
            "experimental-cc-routine-2026-04-01",
            "reactions",
            "workflow_dispatch",
        ),
    ),
    (
        "docs/loop.md",
        ("needs-maintainer", "ready-for-maintainer", "/decision 1", "GITHUB_TOKEN"),
    ),
    (".claude/settings.json", ("SessionStart", "scripts/cloud_session_start.sh")),
    (
        "scripts/cloud_session_start.sh",
        ("CLAUDE_CODE_REMOTE", "uv sync --all-extras", "scripts/loop_env.py"),
    ),
    ("scripts/loop_env.py", ("/backlot-loop/", "CLAUDE_ENV_FILE")),
)


@pytest.mark.parametrize(("path", "needles"), _LOOP_FILES, ids=[p for p, _ in _LOOP_FILES])
def test_loop_files_are_in_place(path, needles):
    text = (REPO / path).read_text(encoding="utf-8")
    missing = [n for n in needles if n not in text]
    assert not missing, f"{path} lacks: {missing}"
