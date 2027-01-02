"""The ``backlot`` console script — every command and every option it accepts, declared here.

    backlot serve                       # uvicorn backlot.main:app, on backlot.protocol
    backlot import <corpus.jsonl>       # backlot.importer.byo   (--type byo, the default)
    backlot import --type enterpriserag-bench   # backlot.importer.erb, no options
    backlot export out/                 # the bench as a BYO artifact instead of a database
    backlot status                      # what the data dir currently holds
    backlot mcp                         # every source as MCP tools over stdio (backlot.mcp)

This module is the ONE place the command line is defined. Importers expose plain functions taking
keyword arguments, and the flags that drive them are the parameters below, so ``backlot import
--help`` is assembled from this file alone rather than from three ``argparse`` parsers.

``import`` keeps both corpus types behind one command (``--type``) because the bench importer has no
options of its own — writing an artifact is ``export``. So every option on ``import`` is BYO's, and
one given under the bench type is refused rather than ignored — see
``_reject_byo_flags_under_bench``.
"""

from __future__ import annotations

import os
import sys
from enum import Enum
from pathlib import Path
from typing import Annotated, NoReturn, Optional

import typer

from backlot import mcp as _mcp
from backlot.version import version

# The importers and uvicorn are imported inside each command, not here: `serve` must not pay for
# `backlot.importer.erb` (2,400 lines) and `import` must not pull in uvicorn. `backlot.mcp` is the
# exception, imported for the source names its help text lists; it defers fastmcp and the GraphQL
# derivation to the moment a server is built, so the import costs `serve` nothing it did not pay.

# --type value -> the importer it selects. The bench is spelled out in full and has no short alias:
# `erb` is what this codebase calls it among itself, and a caller reading `--type erb` learns nothing
# about what is being downloaded. The cost of the abbreviation lands on the person who did not write
# the code, so it is not offered.
# The sources `backlot diff` can compare, named here so `--help` lists them without importing
# backlot.fidelity (and httpx's TLS stack) on every other command.
FIDELITY_SOURCES = (
    "confluence",
    "fireflies",
    "google_drive",
    "github",
    "gmail",
    "hubspot",
    "jira",
    "linear",
    "msteams",
    "notion",
    "s3",
    "slack",
)


def _echo_findings(heading: str, findings: list, colour: str) -> None:
    """A heading and its findings: what and where, then why, wrapped to the terminal.

    Wrapped because a `detail` is a sentence, not a label — the S3 probe's runs past two hundred
    characters — and forty of them unwrapped is a wall nobody reads to the end of.

    Styling carries the same three jobs everywhere in this command: bold is identity (which source,
    which field), colour is severity, dim is the supporting sentence. `typer.echo` strips the codes
    when it is not writing to a terminal, so a redirected run stays plain text.

    On stderr, like the summary that follows: a run that found something is reporting a problem,
    and a caller redirecting stdout to a file still wants to see it.
    """
    import shutil
    import textwrap

    width = max(60, min(shutil.get_terminal_size((100, 24)).columns, 100))
    typer.echo(typer.style(heading, fg=colour, bold=True), err=True)
    for f in findings:
        kind = typer.style(f.kind, fg=colour)
        typer.echo(f"     {kind}  {typer.style(f.path, bold=True)}", err=True)
        for line in textwrap.wrap(f.detail, width - 7) or [""]:
            typer.echo(typer.style(f"       {line}", dim=True), err=True)


def _emit_json(source: str, endpoints: tuple[str, ...], findings: list, **groups) -> None:
    """The same result as a JSON object on stdout, and nothing else there.

    Nothing else, so the output pipes: the human form writes its findings to stderr and its summary
    to stdout, which would put prose in the middle of a document a caller is parsing.
    """
    import json

    payload = {
        "source": source,
        "endpoints": list(endpoints),
        "total": len(findings),
        **{name: [f.as_dict() for f in group] for name, group in groups.items() if name != "path"},
    }
    if "path" in groups:
        payload["baseline"] = str(groups["path"])
    typer.echo(json.dumps(payload, indent=2))


def _credentials(pairs: "list[str] | None") -> dict[str, str]:
    """``--credential NAME=VALUE`` repeated, as a mapping.

    A value may itself contain `=` (a base64 secret routinely ends in one), so only the first
    separator splits.
    """
    out = {}
    for pair in pairs or ():
        name, sep, value = pair.partition("=")
        if not sep or not name.strip():
            raise typer.BadParameter(
                f"expected NAME=VALUE, got {pair!r}", param_hint="'--credential'"
            )
        out[name.strip()] = value
    return out


def _baseline_unusable(e: Exception) -> NoReturn:
    """Exit 3, as for a missing credential: the file is this repository's to fix, and exit 2 would
    leave the schedule green. A key the file lacks is named as one."""
    what = f"it has no {e} key" if isinstance(e, KeyError) else e
    typer.echo(
        typer.style(f"📄 the baseline cannot be used: {what}", fg="red", bold=True), err=True
    )
    raise typer.Exit(3) from e


def _today() -> str:
    from datetime import date

    return date.today().isoformat()


BYO, BENCH = "byo", "enterpriserag-bench"
IMPORTER_TYPES = (BYO, BENCH)

_BYO_PANEL = "BYO corpus options (--type byo)"


class LogLevel(str, Enum):
    """uvicorn's own log levels, as an enum so click REJECTS anything else.

    Declared rather than left as a free string: a typo otherwise travels all the way into
    ``uvicorn.config.configure_logging``, which answers with ``KeyError: 'bogus'`` from inside a
    library the caller did not name. Listing the values in help text does not enforce them.
    """

    critical = "critical"
    error = "error"
    warning = "warning"
    info = "info"
    debug = "debug"
    trace = "trace"


app = typer.Typer(
    name="backlot",
    # Bare `backlot` prints the command list instead of a usage error. A CLI whose whole surface is
    # a handful of commands has nothing to gain from making you type `--help` to see them.
    no_args_is_help=True,
    add_completion=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Enterprise SaaS APIs (Slack, Gmail, Drive, Teams, GitHub, Jira, Confluence, Notion, S3, "
    "HubSpot, Linear, Fireflies) over your own corpus, with per-document ACLs.",
    epilog="Run `backlot <command> --help` for a command's own options.",
)


def _use_data_dir(data_dir: Path | None) -> None:
    """Point this run's settings at ``data_dir``.

    Written through the environment and the settings cache rather than by passing a path down every
    call: ``Settings`` reads ``BACKLOT_DATA_DIR`` and ``get_settings`` is ``lru_cache``d, so this is
    the same mechanism the env var itself uses — and the same one the test suite uses to aim a run at
    a tmp dir — instead of a second way for a data dir to arrive.
    """
    if data_dir is None:
        return
    from backlot.config import get_settings

    os.environ["BACKLOT_DATA_DIR"] = str(data_dir)
    get_settings.cache_clear()


def _human_size(n: int) -> str:
    """Bytes -> a size a reader can act on.

    Scaled rather than always MB: a 4KB file printed as ``0.0 MB`` hides exactly what the number is
    there to reveal, since a truncated download is the reason to look at the size at all.
    """
    for unit, cutoff in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= cutoff:
            return f"{n / cutoff:.1f} {unit}"
    return f"{n} byte(s)"


def _unreadable_corpus(db_path: Path) -> str | None:
    """Why the file at ``db_path`` is not a usable corpus, or None if it looks like one.

    Reads the SCHEMA, never the rows. `/health` defers its per-source ``COUNT(*)`` to a background
    thread precisely because counting is slow on a large cold DB, so a check that runs before the
    server binds cannot afford to count. This catches the three shapes that reach the corpus path in
    practice: something that is not a database, a truncated one, and a database that is not this
    application's.
    """
    import sqlite3

    from backlot import store

    try:
        conn = store.connect_ro(db_path)
        try:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()
    except sqlite3.Error as e:
        return str(e)
    missing = sorted(t for t in store.SOURCE_TABLE.values() if t not in tables)
    if missing:
        return f"not a Backlot corpus — {len(missing)} table(s) missing, e.g. {missing[0]}"
    return None


DataDir = Annotated[
    Optional[Path],
    typer.Option(
        "--data-dir",
        metavar="DIR",
        help="where the corpus lives (overrides BACKLOT_DATA_DIR) — how you keep several "
        "corpora side by side  [default: ./data]",
        rich_help_panel="Common",
    ),
]


@app.callback(invoke_without_command=True)
def _root(
    version_: Annotated[
        bool,
        typer.Option("--version", help="show the installed version and exit", is_eager=True),
    ] = False,
) -> None:
    if version_:
        typer.echo(f"backlot {version()}")
        raise typer.Exit()


# --------------------------------------------------------------------------- serve


DisableTelemetry = Annotated[
    bool,
    typer.Option(
        "--disable-telemetry",
        help="send no usage telemetry from the server this starts (docs/telemetry.md)",
    ),
]


def _disable_telemetry() -> None:
    """Turn telemetry off for this process and every server it starts, which inherit its env."""
    os.environ["BACKLOT_TELEMETRY"] = "0"
    from backlot.config import get_settings

    get_settings.cache_clear()


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="bind address")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="bind port")] = 8000,
    # "--reload" spelled out, not left to typer: a bool option with no explicit name renders as a
    # `--reload/--no-reload` pair, exposing a second flag this CLI does not want.
    reload: Annotated[
        bool, typer.Option("--reload", help="restart on source changes (development)")
    ] = False,
    log_level: Annotated[
        Optional[LogLevel],
        typer.Option(help="uvicorn log level  [default: info]"),
    ] = None,
    # Behind a TLS-terminating proxy/ALB, proxy headers make the app honour X-Forwarded-Proto/Host
    # and emit https self-URLs, which clients that follow returned URLs (PyGithub) need. uvicorn has
    # them on by default, so the flag that carries weight is the negative one.
    proxy_headers: Annotated[
        bool,
        typer.Option(
            "--proxy-headers/--no-proxy-headers",
            help="honour X-Forwarded-* headers (uvicorn's default is on)",
        ),
    ] = True,
    forwarded_allow_ips: Annotated[
        Optional[str],
        typer.Option(
            metavar="IPS",
            help="comma-separated proxy IPs to trust X-Forwarded-* from, or * for any "
            "[default: 127.0.0.1]",
        ),
    ] = None,
    data_dir: DataDir = None,
    disable_telemetry: DisableTelemetry = False,
    # `serve()` passes the two options below, and nothing else in Backlot does; they are not options
    # to type, so `--help` leaves them out.
    exit_on_stdin_close: Annotated[
        bool,
        typer.Option(
            "--exit-on-stdin-close",
            hidden=True,
            help="stop serving once stdin reaches end of file",
        ),
    ] = False,
    address_file: Annotated[
        Optional[Path],
        typer.Option(
            "--address-file",
            hidden=True,
            help="write the address and port the server bound to this file once it accepts "
            "connections",
        ),
    ] = None,
) -> None:
    """Serve Backlot APIs over the corpus in the data dir.

    Every default here is uvicorn's own but backlot.protocol for HTTP, no `server` header and no WebSocket upgrade.
    """  # noqa: E501 — one source line per paragraph: typer renders a docstring newline as a line break, so a wrapped paragraph reaches the help screen broken mid-sentence.
    _use_data_dir(data_dir)
    if disable_telemetry:
        _disable_telemetry()
    from backlot.config import get_settings

    settings = get_settings()
    # Checked before uvicorn starts: without it the process prints its startup banner, binds the
    # port, and only then fails inside the lifespan — which reads as a broken install rather than a
    # bad data dir. Existence is not enough: a truncated or corrupt file passes it and dies in the
    # lifespan with `sqlite3.DatabaseError: file is not a database`, the very shape this removes.
    problem = (
        f"{settings.db_path.name} is missing"
        if not settings.db_path.exists()
        else _unreadable_corpus(settings.db_path)
    )
    if problem:
        typer.echo(
            f"no usable corpus in {settings.data_dir} ({problem}).\n"
            f"Build one first:  backlot import --bundled     # the corpus shipped in the package\n"
            f"                  backlot import <corpus.jsonl>",
            err=True,
        )
        raise typer.Exit(2)
    if settings.tokens_path.exists():
        from backlot.config import load_yaml_mapping

        try:
            load_yaml_mapping(settings.tokens_path)
        except ValueError as exc:
            typer.echo(f"invalid {settings.tokens_path.name}: {exc}", err=True)
            raise typer.Exit(2) from exc

    if exit_on_stdin_close:
        _stop_at_stdin_eof()
    import uvicorn

    from backlot.protocol import Protocol

    options = dict(
        host=host,
        port=port,
        # .value, not the member: uvicorn stores what it is given and this keeps a plain str out of
        # its config rather than a str subclass.
        log_level=log_level.value if log_level else None,
        proxy_headers=proxy_headers,
        forwarded_allow_ips=forwarded_allow_ips,
        # the class, not its import string, which uvicorn resolves only from 0.36 on; --reload
        # pickles it by reference
        http=Protocol,
        # The app writes `Date` itself (``backlot.main._Dated``); uvicorn's would be a second one,
        # and one that can name the second before the answer's
        date_header=False,
        # off: uvicorn would write `server: uvicorn` ahead of an answer's own headers, a second
        # `server` beside the 404 `google.front_end_not_found` serves, which Google Drive answered
        # with `Server: ESF` alone (2026-11-23)
        server_header=False,
        # off: with a WebSocket library installed, uvicorn takes a `Connection: Upgrade` and
        # `Upgrade: websocket` request into its handshake, a 400 without `Sec-WebSocket-Key` and
        # a 403 with one. api.github.com and S3 hand no connection to a WebSocket: S3 answered
        # the GET's own 404 NoSuchBucket with or without the key (2026-11-02). With it off the
        # app gets the request as a plain one, which is S3's answer. Not modelled: GitHub's
        # `text/html` 400 for an upgrade without a key and its 200 with an empty body and no
        # `Content-Type` for one with a key, and a request in the same read behind an upgrade,
        # which goes unanswered.
        ws="none",
    )
    # The app is passed as an import STRING because that is what --reload requires.
    app = "backlot.main:app"
    if address_file is not None:
        _serve_writing_address(uvicorn.Config(app, **options), address_file)
    else:
        uvicorn.run(app, reload=reload, **options)


def _serve_writing_address(config, address_file: Path) -> None:
    """Run the server ``uvicorn.run`` runs for ``config``, and write the address and port it bound
    to ``address_file``, space-separated, once it accepts connections there.

    It runs one server in this process, which is what ``uvicorn.run`` runs when neither
    ``--reload`` nor ``WEB_CONCURRENCY`` asks for more processes. The locked uvicorn 0.52.4 raises
    ``KeyboardInterrupt`` again after shutting down on Ctrl+C, and its ``uvicorn.run`` ends with 0
    there; uvicorn 0.29 leaves the exit with its startup-failure code to ``uvicorn.run`` after a
    failed lifespan startup.

    A host name binds every address it resolves to, each with a bind to port 0 of its own, and
    those binds can draw different ports (``localhost`` on macOS, 2026-11-11: 127.0.0.1 and ::1 on
    two ports), so the file names one address with its port rather than a port alone."""
    import uvicorn
    from uvicorn.main import STARTUP_FAILURE

    class Server(uvicorn.Server):
        async def startup(self, sockets=None) -> None:
            await super().startup(sockets=sockets)
            if self.started:
                address, port = self.servers[0].sockets[0].getsockname()[:2]
                partial = address_file.with_name(f"{address_file.name}.partial")
                partial.write_text(f"{address} {port}", encoding="utf-8")
                os.replace(partial, address_file)

    server = Server(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(STARTUP_FAILURE)


def _stop_at_stdin_eof() -> None:
    """Send this process SIGTERM once its stdin reaches end of file.

    uvicorn answers that SIGTERM with its graceful shutdown: measured on 2026-10-13 on macOS and on
    Windows 11, logging at `info`, the log ended with "Application shutdown complete." and
    "Finished server process". An end of file that comes before uvicorn has installed its handlers
    meets SIGTERM's default instead, which on macOS ended the process before it logged a line.

    It reads the descriptor: a ``sys.stdin.buffer`` read holds the stream's lock, and an exit that
    finalizes the interpreter with stdin open then aborts with "Fatal Python error" (macOS,
    2026-10-13)."""
    import signal
    import threading

    fd = sys.stdin.fileno()

    def wait() -> None:
        while os.read(fd, 65536):
            pass
        signal.raise_signal(signal.SIGTERM)

    threading.Thread(target=wait, name="backlot-stdin-eof", daemon=True).start()


# --------------------------------------------------------------------------- import

# The BYO options, and the default that means "not given". Kept as data so the check below names the
# offending flags in the user's own spelling. There is no bench counterpart: importing the bench
# takes no options at all, which is why every one of these is refused under the bench type.
_BYO_ONLY: dict[str, object] = {
    "--bundled": False,
    "--append": False,
    "--dry-run": False,
    "--roster": None,
    "--id-map": None,
}


def _reject_byo_flags_under_bench(supplied: dict[str, object]) -> None:
    """Fail when a BYO option is given with the bench type, which has no options of its own.

    Named explicitly because "unrecognized argument" is not what happened — the flag is real, just
    not for this importer — and because the alternative is ignoring it in silence.
    """
    offenders = [flag for flag, unset in _BYO_ONLY.items() if supplied[flag] != unset]
    if not offenders:
        return
    raise typer.BadParameter(
        f"{', '.join(offenders)} {'belongs' if len(offenders) == 1 else 'belong'} to "
        f"--type {BYO}, and --type {BENCH} is in effect"
    )


@app.command("import")
def import_(
    corpus: Annotated[
        Optional[Path],
        # No rich_help_panel: typer renders arguments in a panel of their own even when it shares a
        # title with an options panel, so naming it _BYO_PANEL printed that heading twice. The help
        # text carries the `--type byo` qualifier instead.
        typer.Argument(
            # Spelled the way the errors below spell it: usage said `[corpus]` while a rejection said
            # `Invalid value for 'CORPUS'`, which reads as two different arguments.
            metavar="[CORPUS]",
            help="[--type byo] a JSONL corpus file, a .jsonl.gz, or a directory holding "
            "manifest.json + data/<source>/part-*.jsonl.gz shards",
        ),
    ] = None,
    corpus_type: Annotated[
        str,
        typer.Option(
            "--type",
            "-t",
            metavar="{byo,enterpriserag-bench}",
            help="what kind of corpus to import: `byo` reads a BYO-JSONL corpus, a `.jsonl.gz`, or "
            "a sharded artifact directory; `enterpriserag-bench` downloads and imports "
            "EnterpriseRAG-Bench",
            rich_help_panel="Common",
        ),
    ] = BYO,
    data_dir: DataDir = None,
    # --- BYO ---------------------------------------------------------------
    bundled: Annotated[
        bool,
        typer.Option(
            "--bundled",
            help="load the hello-world corpus bundled with the package instead of a path of your "
            "own — the one thing an install from a wheel can serve with no data to hand",
            rich_help_panel=_BYO_PANEL,
        ),
    ] = False,
    append: Annotated[
        bool,
        typer.Option(
            "--append",
            help="add to the existing DB instead of resetting",
            rich_help_panel=_BYO_PANEL,
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="validate the corpus only; don't touch the DB",
            rich_help_panel=_BYO_PANEL,
        ),
    ] = False,
    roster: Annotated[
        Optional[Path],
        typer.Option(
            help="roster YAML naming the corpus's principals; with it, principals/groups/tokens "
            "come from the file instead of from the records",
            rich_help_panel=_BYO_PANEL,
        ),
    ] = None,
    id_map: Annotated[
        Optional[Path],
        typer.Option(
            "--id-map",
            help="write a JSON manifest mapping each record's dataset id to the id it is served "
            "under, plus container ids — the corpus's own ids are seeds the DB never stores, so "
            "tooling that checks documents by id joins through this file",
            rich_help_panel=_BYO_PANEL,
        ),
    ] = None,
) -> None:
    """Build the data dir from a corpus.

    Two importers behind one command, chosen with --type. Importing the bench takes no options of its own, so every option below is BYO's, and passing one with `--type enterpriserag-bench` is an error rather than silently ignored.
    """  # noqa: E501 — see the note on `serve`: a paragraph must be one source line.
    if corpus_type not in IMPORTER_TYPES:
        raise typer.BadParameter(
            f"{corpus_type!r} is not one of {', '.join(IMPORTER_TYPES)}", param_hint="'--type'"
        )
    # _use_data_dir AFTER the checks, in both branches: it writes the environment and clears the
    # settings cache, and a call that is about to be rejected should leave neither behind.
    if corpus_type != BYO:
        _reject_byo_flags_under_bench(
            {
                "--bundled": bundled,
                "--append": append,
                "--dry-run": dry_run,
                "--roster": roster,
                "--id-map": id_map,
            }
        )
        if corpus is not None:
            raise typer.BadParameter(
                f"--type {BENCH} downloads its own corpus; a path is only for --type {BYO}",
                param_hint="'CORPUS'",
            )
        _use_data_dir(data_dir)
        from backlot.importer import erb

        raise typer.Exit(erb.run())

    if bundled == bool(corpus):
        # Exactly one source. Both mistakes are named in one message because a reader who typed
        # neither needs to learn that --bundled exists, and one who typed both needs to learn they
        # conflict.
        raise typer.BadParameter(
            "give a corpus path or --bundled (the corpus bundled with the package), not both",
            param_hint="'CORPUS'",
        )
    if dry_run and id_map is not None:
        # The map records ids an import ASSIGNED; a validation pass assigns none, so an empty or
        # stale file would be worse than the refusal. `byo.run` refuses it too, for the library
        # entry point — here it is a parameter conflict like the ones above, and answers like one.
        raise typer.BadParameter(
            "--id-map records the ids an import assigns; --dry-run assigns none",
            param_hint="'--id-map'",
        )
    if bundled:
        from backlot.server import HELLO_CORPUS

        corpus = HELLO_CORPUS

    _use_data_dir(data_dir)
    from backlot.importer import byo

    raise typer.Exit(byo.run(corpus, append=append, dry_run=dry_run, roster=roster, id_map=id_map))


# --------------------------------------------------------------------------- export


@app.command()
def export(
    out_dir: Annotated[
        Path,
        typer.Argument(
            metavar="DIR",
            help="where to write corpus.jsonl + roster.yaml (or the shards + manifest.json)",
        ),
    ],
    shard_records: Annotated[
        Optional[int],
        typer.Option(
            metavar="N",
            help="write data/<source>/part-*.jsonl.gz shards of N records each plus "
            "manifest.json, instead of one corpus.jsonl — what half a million documents need to "
            "be distributable",
        ),
    ] = None,
    data_dir: DataDir = None,
) -> None:
    """Write EnterpriseRAG-Bench out as a BYO-JSONL artifact instead of a database.

    `backlot import` loads the result to a database equivalent to importing the bench directly. Its own command rather than a flag on `import`, because it writes an artifact and imports nothing.
    """  # noqa: E501 — see the note on `serve`: a paragraph must be one source line.
    if shard_records is not None and shard_records < 1:
        # 0 makes `n >= shard_records` always true: one shard per record, 600k files for the bench,
        # which is the very thing sharding was added to avoid.
        raise typer.BadParameter("must be at least 1", param_hint="'--shard-records'")
    # Created here, before the ~1GB fetch, and with the failure named: an unwritable or mistyped
    # destination otherwise surfaced as a pathlib traceback out of the middle of the export.
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise typer.BadParameter(
            f"cannot create {out_dir}: {e.strerror}", param_hint="'DIR'"
        ) from e
    _use_data_dir(data_dir)

    from backlot.importer import erb

    raise typer.Exit(erb.run_export(out_dir, shard_records=shard_records))


# --------------------------------------------------------------------------- status


@app.command()
def status(data_dir: DataDir = None) -> None:
    """Report what the data dir holds: the corpus, its per-source counts, and the roster size.

    Answers "did my import land, and what is in it" without starting a server or opening sqlite by hand. Exits 1 when there is no corpus, so it works as a shell guard.
    """  # noqa: E501 — see the note on `serve`: a paragraph must be one source line.
    _use_data_dir(data_dir)
    from backlot.config import get_settings

    settings = get_settings()
    typer.echo(f"data dir: {settings.data_dir}")
    if not settings.db_path.exists():
        typer.echo(f"corpus:   none ({settings.db_path.name} is missing)")
        typer.echo("Build one with `backlot import --bundled` or `backlot import <corpus.jsonl>`.")
        raise typer.Exit(1)
    if settings.tokens_path.exists():
        from backlot.config import load_yaml_mapping

        try:
            load_yaml_mapping(settings.tokens_path)
        except ValueError as exc:
            typer.echo(f"tokens:   invalid {settings.tokens_path.name}: {exc}", err=True)
            raise typer.Exit(1) from exc

    from backlot import store

    size = _human_size(settings.db_path.stat().st_size)
    # A file that is present but not a corpus: a truncated copy, an interrupted import, or something
    # else entirely at that path. This command exists to diagnose the data dir, so it has to REPORT
    # that rather than raise sqlite's error through a traceback.
    if problem := _unreadable_corpus(settings.db_path):
        typer.echo(f"corpus:   {settings.db_path} ({size}) — unreadable: {problem}", err=True)
        typer.echo(
            "Not a Backlot corpus, or incomplete. Rebuild it with `backlot import`.", err=True
        )
        raise typer.Exit(1)

    conn = store.connect_ro(settings.db_path)
    try:
        counts = {
            src: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            for src, tbl in store.SOURCE_TABLE.items()
        }
        # The counts above are rows, and parsing turns one Slack transcript into many message
        # rows, so the two numbers differ by design.
        source_docs = store.read_meta(conn, "source_documents")
    finally:
        conn.close()

    typer.echo(f"corpus:   {settings.db_path} ({size})")
    typer.echo(
        f"documents: {sum(counts.values())} row(s)"
        + (f" from {source_docs} source document(s)" if source_docs else "")
    )
    for src, n in sorted(counts.items()):
        if n:
            typer.echo(f"  {src:14s} {n}")
    empty = sorted(src for src, n in counts.items() if not n)
    if empty:
        typer.echo(f"  (no documents: {', '.join(empty)})")

    if settings.tokens_path.exists():
        from backlot.config import load_yaml_mapping

        data = load_yaml_mapping(settings.tokens_path)
        users = data.get("users") or {}
        typer.echo(
            f"tokens:   {len(users)} in {settings.tokens_path.name}, org {data.get('org', '?')}"
        )
    else:
        typer.echo(f"tokens:   none ({settings.tokens_path.name} is missing)")


# --------------------------------------------------------------------------- mcp


@app.command()
def mcp(
    sources: Annotated[
        Optional[list[str]],
        typer.Option(
            "--source",
            metavar="SOURCE",
            help="serve only this source (repeatable); one of "
            + ", ".join(_mcp.SOURCES)
            + ". Without it every source is served, each tool namespaced as <source>_<tool>",
        ),
    ] = None,
    url: Annotated[
        Optional[str],
        typer.Option(
            "--url",
            metavar="URL",
            help="the Backlot server to bridge; without it, the one on 127.0.0.1:8000 if it "
            "answers, else one started here over the data dir's corpus",
        ),
    ] = None,
    user: Annotated[
        Optional[str],
        typer.Option(
            "--user",
            metavar="EMAIL",
            help="answer every tool call as this person, so Backlot's per-document ACL applies "
            "(an email from GET /_meta/users); without it, the admin, who sees everything",
        ),
    ] = None,
    depth: Annotated[
        Optional[int],
        typer.Option(
            "--depth",
            metavar="N",
            help="for linear and fireflies: how many object levels a tool's generated selection "
            "set reaches; without it 1 for linear and 2 for fireflies",
        ),
    ] = None,
    data_dir: DataDir = None,
    disable_telemetry: DisableTelemetry = False,
) -> None:
    """Serve Backlot's sources as MCP tools over stdio, starting a server if none is running.

    This is the command an MCP client runs: `claude mcp add backlot -- backlot mcp`. It bridges the server at --url, which must answer; without --url, the one on the default port if a Backlot server is there, else one it starts over the data dir's corpus (the bundled one when the data dir is empty) and stops when the client disconnects. `--user` resolves one person's credentials for every source at once — bearer token, Atlassian's Basic spelling, S3's signing keys — so the per-document ACL decides each answer.
    """  # noqa: E501 — see the note on `serve`: a paragraph must be one source line.
    for source in sources or ():
        if source not in _mcp.SOURCES:
            raise typer.BadParameter(
                f"{source!r} is not one of {', '.join(_mcp.SOURCES)}", param_hint="'--source'"
            )
    if depth is not None and sources and not set(sources) & set(_mcp.GRAPHQL_SOURCES):
        raise typer.BadParameter(
            f"--depth applies to {' and '.join(_mcp.GRAPHQL_SOURCES)}, and neither is selected",
            param_hint="'--depth'",
        )
    if depth is not None and depth < 1:
        raise typer.BadParameter("must be at least 1", param_hint="'--depth'")
    _use_data_dir(data_dir)
    if disable_telemetry:
        _disable_telemetry()
    _mcp.run(sources, url=url, user=user, depth=depth)


# --------------------------------------------------------------------------- diff


@app.command()
def diff(
    source: Annotated[
        str,
        typer.Option(
            "--source", "-s", help=f"which source to compare: {', '.join(sorted(FIDELITY_SOURCES))}"
        ),
    ],
    credential: Annotated[
        Optional[list[str]],
        typer.Option(
            "--credential",
            metavar="NAME=VALUE",
            help="a credential this source needs, repeatable; prefer the environment, which is "
            "where each source looks by default and which `ps` does not show",
        ),
    ] = None,
    baseline_dir: Annotated[
        Optional[Path],
        typer.Option(
            "--baseline-dir",
            metavar="DIR",
            help="where the acknowledged divergences live [default: the one shipped in the package]",
        ),
    ] = None,
    update_baseline: Annotated[
        bool,
        typer.Option("--update-baseline", help="rewrite the baseline to acknowledge what is found"),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="print the result as JSON on stdout and nothing else, for piping into something",
        ),
    ] = False,
) -> None:
    """Compare the schema Backlot serves against the vendor's own, in both directions.

    Fidelity is measured, never assumed — and until this command a measurement only happened when someone went looking. Run on a schedule, it is what notices the vendor changing something in March. Divergences already read and accepted live in `backlot/fidelity/baseline/<source>.json`, so a run reports what is NEW; accepting one is a file change that goes through review. Exits 1 when anything is unacknowledged or the baseline acknowledges a divergence the vendor no longer has, 2 when the vendor's contract could not be read at all — a vendor outage is not a fidelity finding — and 3 when a credential this source declares is not set anywhere or the baseline file cannot be read or written, which is a configuration problem rather than either.
    """  # noqa: E501 — see the note on `serve`: a paragraph must be one source line.
    from backlot.fidelity import (
        BREAKING,
        Baseline,
        CredentialsMissing,
        FidelityError,
        baseline_path,
        measure,
    )
    from backlot.fidelity import COMPARISONS as _SOURCES

    if source not in _SOURCES:
        raise typer.BadParameter(
            f"no schema comparison for {source!r}; one of {sorted(_SOURCES)}",
            param_hint="'--source'",
        )
    spec = _SOURCES[source]
    try:
        measured = measure(spec, _credentials(credential))
    except CredentialsMissing as e:
        # Exit 3, not 2: a credential nobody set is this repository's misconfiguration, and
        # answering it like a vendor outage leaves the source uncompared with the run green.
        typer.echo(typer.style(f"🔑 {e}", fg="red", bold=True), err=True)
        raise typer.Exit(3) from e
    except FidelityError as e:
        # Exit 2, distinct from a finding: a scheduled job must be able to tell "the vendor moved"
        # from "we could not ask", and only the first is this project's bug.
        typer.echo(f"could not read the vendor's schema: {e}", err=True)
        raise typer.Exit(2) from e

    findings = measured.findings
    path = (baseline_dir / f"{source}.json") if baseline_dir else baseline_path(source)
    try:
        baseline = (
            Baseline.load(path).identified_as(source, spec.endpoints)
            if path.exists()
            else Baseline.empty(source, spec.endpoints)
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        _baseline_unusable(e)
    stale = baseline.resolved(findings)
    fresh = baseline.unacknowledged(findings)
    breaking = [f for f in fresh if f.severity == BREAKING]

    if update_baseline:
        # A `gap` is scope and is acknowledged freely. A `breaking` finding means Backlot
        # contradicts the vendor, which is a bug by this project's own rule, so no flag here
        # silences one: acknowledging it is a hand edit to the baseline file, where a reviewer sees
        # the note explaining why the vendor's shape is not being matched. One already acknowledged
        # that way stays acknowledged — this rewrites the file, it does not re-litigate it. That
        # holds even when the vendor's shape has moved under the entry and the run is reporting it
        # again: dropping it would delete the note, which is the record of the reasoning, so it
        # stays in the file and stays reported until someone rewrites it by hand.
        kept = [f for f in findings if f not in breaking or f.key in baseline.acknowledged]
        try:
            baseline.write(path, kept, measured=_today(), surface=measured.surface)
        except (OSError, ValueError) as e:
            _baseline_unusable(e)
        if as_json:
            _emit_json(
                source,
                spec.endpoints,
                findings,
                acknowledged=kept,
                unacknowledged=breaking,
                path=path,
            )
        else:
            name = typer.style(path.name, bold=True)
            typer.echo(
                typer.style("📝 ", fg="green")
                + f"{name} now acknowledges {len(kept)} divergence(s)"
            )
            typer.echo(typer.style(f"   {path}", dim=True))
            if breaking:
                typer.echo("")
                _echo_findings(
                    f"❌ left unacknowledged ({len(breaking)}) — each is a bug, not a gap",
                    breaking,
                    "red",
                )
                typer.echo(
                    f"\n   Fix them, or acknowledge one by hand in {path.name}: on the element its "
                    f"path names, add its `kind`, `severity`, `detail` and a `note` saying why the "
                    f"vendor's shape is not being matched.",
                    err=True,
                )
        if breaking:
            raise typer.Exit(1)
        return

    # A stale entry fails the run as a new finding does; docs/fidelity.md says why one is not inert.
    if as_json:
        _emit_json(source, spec.endpoints, findings, new=fresh, resolved=stale)
        if fresh or stale:
            raise typer.Exit(1)
        return

    typer.echo(
        "🔍 "
        + typer.style(source, bold=True)
        + typer.style(" · " + ", ".join(spec.endpoints), dim=True)
    )
    # Green only for a run that passes: a stale entry fails it with nothing new.
    new_count = typer.style(
        f"{len(fresh)} new", fg="red" if fresh else "yellow" if stale else "green", bold=True
    )
    typer.echo(
        typer.style(
            f"   {len(findings)} divergence(s) · {len(findings) - len(fresh)} acknowledged · ",
            dim=True,
        )
        + new_count
    )
    if stale:
        typer.echo("")
        typer.echo(
            typer.style(
                f"🧹 acknowledged but no longer diverging ({len(stale)}) — rerun with "
                "--update-baseline",
                fg="yellow",
                bold=True,
            )
        )
        for f in stale:
            typer.echo(f"     {typer.style(f.path, bold=True)}")
    if not fresh:
        if stale:
            raise typer.Exit(1)
        typer.echo("")
        typer.echo(typer.style("✅ nothing new", fg="green", bold=True))
        return

    gaps = [f for f in fresh if f.severity != BREAKING]
    if breaking:
        typer.echo("")
        _echo_findings(
            f"❌ breaking ({len(breaking)}) — Backlot contradicts the vendor", breaking, "red"
        )
    if gaps:
        typer.echo("")
        _echo_findings(
            f"⚠️  gap ({len(gaps)}) — the vendor has surface Backlot does not", gaps, "yellow"
        )
    typer.echo("")
    typer.echo(
        f"   {len(fresh)} new. Fix them, or run --update-baseline to acknowledge the gaps.",
        err=True,
    )
    raise typer.Exit(1)


def module_main(corpus_type: str, argv: list[str]) -> int:
    """Entry point for ``python -m backlot.importer.{byo,erb}`` — that module's own import, spelled
    through the one parser that declares the options.

    The type is FIXED by which module you ran, so a `--type` among the forwarded arguments is
    refused. Left through, it silently won: `python -m backlot.importer.erb --type byo --bundled`
    prepended the bench type, the user's `--type` overrode it, and the BYO importer ran to
    completion from a module named for the other one.
    """
    if any(a == "-t" or a == "--type" or a.startswith("--type=") for a in argv):
        print(
            f"this module IS --type {corpus_type}; use `backlot import` to choose a corpus type",
            file=sys.stderr,
        )
        return 2
    return main(["import", "--type", corpus_type, *argv])


def main(argv: list[str] | None = None) -> int:
    """Entry point for the console script, ``python -m backlot``, and the tests.

    Returns an exit code rather than raising, so callers can drive it as a function.

    Runs the app in click's STANDALONE mode and translates the ``SystemExit`` it raises, instead of
    passing ``standalone_mode=False`` and catching the exceptions itself: typer vendors its own copy
    of click (``typer._click``), so ``typer.BadParameter is click.BadParameter`` is False and a
    usage error is not an instance of anything importable from the top-level ``click``. Standalone
    mode is also what formats those errors, so this way the message a user sees is typer's own.

    ``prog_name`` is passed because ``sys.argv[0]`` is the interpreter under ``python -m`` and
    ``-c``, which would otherwise appear in every usage line and help screen.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        app(args=args, prog_name="backlot")
    except SystemExit as e:
        return _exit_code(e.code)
    return 0


def _exit_code(code: object) -> int:
    """A ``SystemExit`` payload -> a process exit status, by Python's own rules.

    ``int(code)`` is not enough. The importers report a bad corpus as ``SystemExit("<message>")`` —
    eleven places in ``byo.py`` alone, and handing over a malformed corpus is the most common way
    this tool fails — so coercing blindly turned the one diagnostic the user needs into the payload
    of a ``ValueError`` traceback:

        ValueError: invalid literal for int() with base 10: 'line 2: invalid JSON: ...'

    The interpreter's own contract: ``None`` is success, an int is the status, anything else is a
    message printed to stderr with status 1.
    """
    if code is None:
        return 0
    if isinstance(code, int):  # bool is an int, and True -> 1 is what Python does too
        return code
    print(code, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
