"""`scripts/invariance.py`'s comparisons, over recordings written by hand, and its mutations."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests._helpers import script_module

REPO = Path(__file__).resolve().parent.parent


invariance = script_module("invariance")


def _run(
    root: Path,
    *,
    body: dict,
    reset: str,
    outcome="passed",
    lines=(1, 2),
    branches=((1, 2),),
    test="t.py::a",
    teardown=None,
) -> Path:
    for part, rows in {
        "traffic": [
            {
                "test": test,
                "i": 0,
                "request": {"method": "GET", "url": "/x", "headers": [], "body": {"text": ""}},
                "status": 200,
                "headers": [["x-ratelimit-reset", reset]],
                "body": {"text": json.dumps(body)},
            }
        ],
        "outcomes": [{"test": test, "when": "call", "outcome": outcome}]
        + ([{"test": test, "when": "teardown", "outcome": teardown}] if teardown else []),
    }.items():
        (root / part).mkdir(parents=True)
        (root / part / "main.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
        )
    files = {"backlot/x.py": {"executed_lines": list(lines), "executed_branches": branches}}
    (root / "coverage.json").write_text(json.dumps({"files": files}), encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("head", "mode", "found"),
    [
        pytest.param({"body": {"a": 1, "at": 9}, "reset": "8"}, "code", None, id="calibrated"),
        pytest.param({"body": {"a": 2, "at": 7}, "reset": "7"}, "code", "$.a", id="body-leaf"),
        pytest.param(
            {"body": {"a": 1, "at": 7}, "reset": "7s"}, "code", "x-ratelimit-reset", id="header"
        ),
        pytest.param({"body": {"at": 7, "a": 1}, "reset": "7"}, "code", "$ keys", id="key-order"),
        pytest.param(
            {"body": {"a": 1, "at": 7, "e": []}, "reset": "7"}, "code", "$.e", id="empty-list"
        ),
        pytest.param(
            {"body": {"a": 1, "at": 7}, "reset": "7", "outcome": "failed"},
            "code",
            "passed on the base, failed",
            id="outcome",
        ),
        pytest.param(
            {"body": {"a": 1, "at": 7}, "reset": "7", "teardown": "failed"},
            "code",
            "passed on the base, teardown failed on the head",
            id="teardown",
        ),
        pytest.param(
            {"body": {"a": 1, "at": 7}, "reset": "7", "test": "t.py::b"},
            "code",
            "test t.py::a ran on the base and not on the head",
            id="code-test-gone",
        ),
        pytest.param(
            {"body": {"a": 1, "at": 7}, "reset": "7", "test": "t.py::b"},
            "code",
            "test t.py::b ran on the head and not on the base",
            id="code-test-new",
        ),
        pytest.param(
            {"body": {}, "reset": "", "lines": (1,)},
            "tests",
            "lines no longer executed: [2]",
            id="lost-line",
        ),
        pytest.param(
            {"body": {}, "reset": "", "branches": ()},
            "tests",
            "branches no longer taken: [(1, 2)]",
            id="lost-branch",
        ),
        pytest.param({"body": {}, "reset": "", "test": "t.py::b"}, "tests", None, id="renamed"),
        pytest.param(
            {"body": {}, "reset": "", "test": "t.py::b", "outcome": "failed"},
            "tests",
            "test t.py::b is new and failed",
            id="new-failing",
        ),
    ],
)
def test_compare_flags_a_difference_and_only_one_two_base_runs_agree_on(
    tmp_path, capsys, head, mode, found
):
    """`at` and the reset header's digits differ between the two base runs, so they are noise; `a`
    does not, so a head that changes it has changed behaviour."""
    base = _run(tmp_path / "base", body={"a": 1, "at": 7}, reset="7")
    base2 = _run(tmp_path / "base2", body={"a": 1, "at": 8}, reset="8")
    code = invariance._compare(base, _run(tmp_path / "head", **head), mode, base2, limit=5)
    out = capsys.readouterr().out
    assert code == (found is not None)
    assert (found or "invariant") in out


def _exchanges(root: Path, tests: dict[str, list[tuple]]) -> Path:
    """A recording of `tests`, each a list of (url, response body, response headers) exchanges."""
    traffic = [
        {
            "test": test,
            "i": i,
            "request": {"method": "GET", "url": url, "headers": [], "body": {"text": ""}},
            "status": 200,
            "headers": headers,
            "body": {"text": json.dumps(body)},
        }
        for test, exchanges in tests.items()
        for i, (url, body, headers) in enumerate(exchanges)
    ]
    outcomes = [{"test": test, "when": "call", "outcome": "passed"} for test in tests]
    for part, rows in {"traffic": traffic, "outcomes": outcomes}.items():
        (root / part).mkdir(parents=True)
        (root / part / "main.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
        )
    return root


_FIXTURE = ("/f", {"f": 1}, [])
_OWN = [
    ("/x", {"a": 1}, [["x-remaining", "5"], ["x-limit", "3"], ["x-used", "1"]]),
    ("/x", {"a": 1}, [["x-remaining", "4"], ["x-limit", "2"], ["x-used", "1"]]),
]
_OTHER = ("/g", {"g": 1}, [["x-limit", "10"]])


@pytest.mark.parametrize(
    ("head", "found"),
    [
        pytest.param({"a": _OWN, "b": [_FIXTURE, _OTHER]}, None, id="fixture-moved"),
        pytest.param({"a": [_FIXTURE, *_OWN], "b": [_FIXTURE, _OTHER]}, None, id="fixture-twice"),
        pytest.param(
            {
                "a": [
                    _FIXTURE,
                    ("/x", {"a": 1}, [["x-remaining", "9"], ["x-limit", "3"], ["x-used", "1"]]),
                    _OWN[1],
                ],
                "b": [_OTHER],
            },
            None,
            id="counter",
        ),
        pytest.param(
            {"a": _OWN, "b": [("/f", {"f": 2}, []), _OTHER]}, "$.f", id="fixture-moved-changed"
        ),
        pytest.param(
            {"a": [_FIXTURE, *_OWN], "b": [("/f", {"f": 2}, []), _OTHER]},
            "request 0 of t.py::b was sent by the head only",
            id="fixture-twice-changed",
        ),
        pytest.param(
            {"a": [_FIXTURE, *_OWN], "b": [("/g", {"g": 1}, [["x-limit", "11"]])]},
            "x-limit",
            id="a-limit-a-test-reconfigures-is-compared-elsewhere",
        ),
        pytest.param(
            {
                "a": [_FIXTURE, *[(u, b, [*h[:2], ["x-used", "2"]]) for u, b, h in _OWN]],
                "b": [_OTHER],
            },
            "x-used",
            id="a-counter-name-that-held-still-is-compared",
        ),
        pytest.param(
            {"a": [_FIXTURE, *_OWN, ("/y", {}, [])], "b": [_OTHER]},
            "request 3 of t.py::a was sent by the head only",
            id="request-added",
        ),
    ],
)
def test_compare_pairs_exchanges_by_request_wherever_scheduling_put_them(
    tmp_path, capsys, head, found
):
    """`/f` stands for a module-scoped fixture's request, sent by whichever test needs it first, on
    each worker that runs one; `x-remaining` for a counter, which one test's two identical requests
    see at two values. Without a calibration recording, neither is a difference. `x-limit` varies
    the same way, as a limit a test reconfigures does, and is still compared, as is `x-used`, named
    like a counter but the same on both."""
    base = _exchanges(tmp_path / "base", {"t.py::a": [_FIXTURE, *_OWN], "t.py::b": [_OTHER]})
    head = _exchanges(tmp_path / "head", {f"t.py::{t}": e for t, e in head.items()})
    code = invariance._compare(base, head, "code", None, limit=5)
    out = capsys.readouterr().out
    assert code == (found is not None)
    assert (found or "invariant") in out


@pytest.mark.parametrize(
    ("base", "calibration", "head", "found"),
    [
        pytest.param(
            {"a": [("/x", {"v": 1}, []), ("/x", {"v": 2}, [])], "b": [("/y", {}, [])]},
            {"a": [("/x", {"v": 2}, [])], "b": [("/x", {"v": 1}, []), ("/y", {}, [])]},
            {"a": [("/x", {"v": 1}, []), ("/x", {"v": 999}, [])], "b": [("/y", {}, [])]},
            "$.v",
            id="a-fixture-copy-the-calibration-scheduled-elsewhere",
        ),
        pytest.param(
            {"b": [("/g?sig=1", {}, [])]},
            {"b": [("/g?sig=3", {}, [])]},
            {"b": [("/g?sig=2", {}, [])]},
            None,
            id="a-signed-request-pairs-in-order",
        ),
    ],
)
def test_compare_learns_noise_from_the_calibration_exchange_with_the_same_answer(
    tmp_path, capsys, base, calibration, head, found
):
    """`/x` is sent by a fixture (`{"v": 1}`) and by `t.py::a` itself (`{"v": 2}`); the calibration
    ran the fixture in `t.py::b`. `sig` stands for a signature that differs on every run."""
    runs = [
        _exchanges(tmp_path / name, {f"t.py::{t}": e for t, e in run.items()})
        for name, run in (("base", base), ("calibration", calibration), ("head", head))
    ]
    code = invariance._compare(runs[0], runs[2], "code", runs[1], limit=5)
    out = capsys.readouterr().out
    assert code == (found is not None)
    assert (found or "invariant") in out


@pytest.mark.parametrize(
    "written", ["backlot/x.py", "backlot\\x.py"], ids=["written-slash", "written-backslash"]
)
def test_coverage_names_a_recordings_files_with_slashes(tmp_path, written):
    files = {written: {"executed_lines": [1]}}
    (tmp_path / "coverage.json").write_text(json.dumps({"files": files}), encoding="utf-8")
    assert invariance._coverage(tmp_path) == {"backlot/x.py": ({1}, set())}


@pytest.mark.parametrize(
    "written", ["backlot/x.py", "backlot\\x.py"], ids=["written-slash", "written-backslash"]
)
@pytest.mark.parametrize(
    ("path", "listed"),
    [
        pytest.param("backlot/x.py", True, id="file"),
        pytest.param("backlot\\x.py", True, id="file-backslash"),
        pytest.param("backlot/", True, id="directory"),
        pytest.param("backlot", True, id="directory-bare"),
        pytest.param("backlot\\", True, id="directory-backslash"),
        pytest.param("backlot/y.py", False, id="another-file"),
        pytest.param("backl", False, id="a-prefix-of-the-directory"),
    ],
)
def test_a_recordings_files_are_named_with_slashes_and_found_by_either_separator(
    tmp_path, capsys, written, path, listed
):
    files = {written: {"executed_lines": [1], "missing_lines": [2]}}
    (tmp_path / "coverage.json").write_text(json.dumps({"files": files}), encoding="utf-8")
    assert invariance._uncovered(tmp_path, [path]) == 0
    listing = "backlot/x.py: 1 line(s) no test executes: [2]\n"
    assert capsys.readouterr().out == (listing if listed else "")


def test_prose_tree_ignores_comments_and_unserved_docstrings_only():
    before = 'def f():\n    """Old."""\n    return 1  # one\n'
    assert invariance._code_tree(before) == invariance._code_tree(
        'def f():\n    """New, longer."""\n    # a comment\n    return 1\n'
    )
    assert invariance._code_tree(before) != invariance._code_tree("def f():\n    return 2\n")
    route = '@router.get("/x")\ndef f():\n    """{}"""\n'
    assert invariance._code_tree(route.format("Old.")) != invariance._code_tree(
        route.format("New.")
    )


@pytest.mark.parametrize(
    ("new", "select", "verdict", "code"),
    [
        pytest.param("return 2", "test_f", "caught", 0, id="caught"),
        pytest.param("return 1  # same", "test_f", "missed", 1, id="missed"),
        pytest.param("return 2", "test_nothing", "no verdict", 2, id="none-selected"),
        pytest.param("return (", "test_f", "no verdict", 2, id="import-broken"),
    ],
)
def test_mutate_answers_only_from_tests_that_ran(tmp_path, capsys, new, select, verdict, code):
    source = tmp_path / "mod.py"
    source.write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "test_mod.py").write_text(
        "from mod import f\n\n\ndef test_f():\n    assert f() == 1\n", encoding="utf-8"
    )
    args = [
        str(tmp_path),
        "-k",
        select,
        "-p",
        "no:cacheprovider",
        "-o",
        "addopts=",
        "--rootdir",
        str(tmp_path),
    ]
    assert invariance._mutate(source, "return 1", new, args) == code
    assert verdict in capsys.readouterr().out
    assert source.read_text(encoding="utf-8") == "def f():\n    return 1\n"


def test_record_keeps_a_tests_exchanges_outcome_and_coverage(tmp_path, monkeypatch):
    """Through the real plugin, on one test of this suite: its plugin refuses any project that does
    not import `backlot` from its own root, so a fixture project could not stand in."""
    monkeypatch.chdir(REPO)
    test = "tests/test_cross_vendor.py::test_meta_users_directory"
    # streams each response with `iter_raw` after the plugin has recorded its body
    streams = "tests/test_github.py::test_github_a_head_is_the_get_with_the_body_left_off"
    out = tmp_path / "rec"
    args = ["record", str(out), test, streams, "-o", "addopts=", "-p", "no:warnings"]
    assert invariance.main(args) == 0
    traffic = invariance._traffic(out)
    # the `org` fixture's directory read, the test's own, then the two repo listings it compares
    assert [
        (t, i, r["request"]["url"].split("?")[0], r["status"])
        for (t, i), r in traffic.items()
        if t == test
    ] == [
        (test, 0, "http://testserver/_meta/users", 200),
        (test, 1, "http://testserver/_meta/users", 200),
        (test, 2, "http://testserver/github/orgs/acme/repos", 200),
        (test, 3, "http://testserver/github/orgs/acme/repos", 200),
    ]
    assert invariance._outcomes(out) == {test: "passed", streams: "passed"}
    assert json.loads((out / "meta.json").read_text(encoding="utf-8"))["passed"] == 2
    assert any(f.startswith("backlot/") for f in invariance._coverage(out))
