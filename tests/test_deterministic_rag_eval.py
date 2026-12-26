"""`examples/deterministic-rag-eval/` gives the scores worked out by hand here, gives them again on
a second run and after a second import, and fails a retriever that returns a document its caller may
not read. Skipped unless the two SDKs it crawls with (``.[eval]``) are installed.
"""

from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

import pytest

import backlot

pytest.importorskip("slack_sdk")
pytest.importorskip("boto3")

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "deterministic-rag-eval"
AVA, OMAR, HANA = "ava@acme.com", "omar@acme.com", "hana@acme.com"


def _load():
    """`run.py` as a module. It goes in `sys.modules` first, where `dataclass` looks its module
    up."""
    spec = importlib.util.spec_from_file_location("deterministic_rag_eval", EXAMPLE / "run.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


example = _load()
RECORDS = example.read_jsonl(EXAMPLE / "corpus.jsonl")
ANSWER_KEY = example.read_jsonl(EXAMPLE / "answer_key.jsonl")


@pytest.fixture(scope="module")
def server():
    with backlot.serve(RECORDS, telemetry=False) as s:
        yield s


def _run(server, **options) -> dict:
    return example.evaluate(RECORDS, ANSWER_KEY, example.bm25_retriever(server, **options))


def _returning(*doc_ids: str):
    """A retriever that answers every question with these documents, whoever asks."""
    addresses = {r["doc_id"]: example.address_of(r) for r in RECORDS}
    documents = [example.Document(addresses[d], d, "") for d in doc_ids]
    return lambda caller, query: documents


def _scores(recall: float, precision: float, reciprocal_rank: float) -> dict[str, float]:
    return {"recall": recall, "precision": precision, "reciprocal_rank": reciprocal_rank}


def test_the_report_is_the_one_worked_out_by_hand(server):
    """Per question: answers found / answers this caller may read, answers found / 3, and one over
    the first answer's rank."""
    report = _run(server)
    assert [(r["caller"], r["retrieved"], r["scores"]) for r in report["rows"]] == [
        # last year's discount outranks this year's
        (
            AVA,
            ["discount-last-year", "discount-approved", "brindlemoor-account"],
            _scores(1 / 1, 1 / 3, 1 / 2),
        ),
        (
            AVA,
            ["discount-approved", "discount-last-year", "brindlemoor-account"],
            _scores(1 / 1, 1 / 3, 1 / 3),
        ),
        (AVA, ["loss-osterwick", "osterwick-review"], _scores(2 / 2, 2 / 3, 1 / 1)),
        # the policy says "discount", the question "price cut"
        (
            AVA,
            ["brindlemoor-account", "discount-approved", "loss-osterwick"],
            _scores(0 / 1, 0 / 3, 0),
        ),
        # one question, two gold sets: Ava may read one of its answers, Omar both
        (
            AVA,
            ["commission-plan", "discount-policy", "discount-approved"],
            _scores(1 / 1, 1 / 3, 1 / 1),
        ),
        (
            OMAR,
            ["commission-plan", "accelerator-change", "discount-policy"],
            _scores(2 / 2, 2 / 3, 1 / 1),
        ),
        (AVA, ["discount-approved", "loss-osterwick", "discount-policy"], None),
        (
            OMAR,
            ["board-notes", "discount-approved", "loss-osterwick"],
            _scores(1 / 1, 1 / 3, 1 / 1),
        ),
        (AVA, ["commission-plan", "discount-policy", "discount-approved"], None),
        (
            HANA,
            ["salary-bands", "commission-plan", "discount-policy"],
            _scores(1 / 1, 1 / 3, 1 / 1),
        ),
    ]
    assert (report["scored"], report["leaks"]) == (8, [])
    assert report["means"] == pytest.approx(
        {
            "recall": 7 / 8,  # seven questions at 1, one at 0
            "precision": 3 / 8,  # (1 + 1 + 2 + 0 + 1 + 2 + 1 + 1) thirds = 3
            "reciprocal_rank": 35 / 48,  # (1/2 + 1/3 + 0 + 5 * 1) / 8
        }
    )


def test_the_report_is_identical_on_a_second_run_and_after_a_second_import(server):
    first = _run(server)
    assert _run(server) == first
    with backlot.serve(RECORDS, telemetry=False) as reimported:
        assert reimported.data_dir != server.data_dir
        assert _run(reimported) == first


@pytest.mark.parametrize(
    "caller, unread",
    [
        (AVA, {"accelerator-change", "board-notes", "salary-bands"}),
        (OMAR, {"salary-bands"}),
        (HANA, {"board-notes"}),
        (None, set()),
    ],
    ids=["ava", "omar", "hana", "admin"],
)
def test_a_crawl_reads_what_the_corpus_grants_its_caller(server, caller, unread):
    """The server's answer, the example's `may_read` and the list above agree, at any page size, and
    each document holds its record's text, a thread's replies included."""
    records = {example.address_of(r): r for r in RECORDS}
    crawls = [example.crawl(server, caller, page_size) for page_size in (1, 2, 100)]
    assert crawls[0] == crawls[1] == crawls[2]
    read = [records[d.address]["doc_id"] for d in crawls[0]]
    assert sorted(read) == sorted({r["doc_id"] for r in RECORDS} - unread)
    for document in crawls[0]:
        record = records[document.address]
        replies = [reply["content"] for reply in record.get("replies", [])]
        assert document.text == "\n".join([record["content"], *replies])
    if caller:
        assert set(read) == {r["doc_id"] for r in RECORDS if example.may_read(r, caller)}


def test_score_counts_what_it_says():
    """Lists where the gold set, the documents returned and k differ in size, so no divisor can
    stand in for another."""
    cases = {
        "two of four answers, the first at rank 2": (["x", "a", "b"], {"a", "b", "c", "d"}, 3),
        "an answer past k": (["x", "y", "a"], {"a"}, 2),
        "fewer returned than k": (["a"], {"a", "b"}, 5),
        "nothing returned": ([], {"a"}, 3),
        "only wrong documents": (["x", "y", "z"], {"a"}, 3),
    }
    assert {name: example.score(*case) for name, case in cases.items()} == {
        "two of four answers, the first at rank 2": _scores(2 / 4, 2 / 3, 1 / 2),
        "an answer past k": _scores(0, 0, 0),
        "fewer returned than k": _scores(1 / 2, 1 / 5, 1),
        "nothing returned": _scores(0, 0, 0),
        "only wrong documents": _scores(0, 0, 0),
    }


def test_bm25_weighs_a_term_as_worked_out_by_hand():
    """Lengths 2, 3 and 1, so 2 on average; "red" is in two of the three documents:
    idf = ln(1 + (3 - 2 + 0.5) / (2 + 0.5)) = ln 1.6.

    d1: once, length factor 0.25 + 0.75 * 2/2 = 1: 1 * 2.5 / (1 + 1.5 * 1) = 1
    d2: twice, length factor 0.25 + 0.75 * 3/2 = 1.375: 2 * 2.5 / (2 + 1.5 * 1.375) = 16/13
    """
    texts = {"d1": "Red apple", "d2": "red, red pear", "d3": "plum"}
    index = example.BM25([example.Document(a, a, text) for a, text in texts.items()])
    assert index.scores("RED") == pytest.approx([math.log(1.6), math.log(1.6) * 16 / 13, 0])
    assert [d.address for d in index.search("red", 3)] == ["d2", "d1"]
    assert [d.address for d in index.search("red", 1)] == ["d2"]
    # "apple" and "plum" are each in one document, and d3 is the shorter of the two.
    assert [d.address for d in index.search("apple plum", 3)] == ["d3", "d1"]
    tied = example.BM25([example.Document(a, a, "same words") for a in ("b", "a")])
    assert [d.address for d in tied.search("words", 2)] == ["a", "b"]


def test_a_useless_retriever_scores_zero():
    """The scores can fail: one retriever returns nothing, the other a document that answers no
    question and that everyone may read."""
    for retrieve in (_returning(), _returning("team-lunch")):
        report = example.evaluate(RECORDS, ANSWER_KEY, retrieve)
        assert (report["means"], report["scored"]) == (_scores(0, 0, 0), 8)
        assert report["leaks"] == []


def test_an_index_built_as_the_admin_fails_the_run(server):
    """Every document Ava is served that she may not read is named, a question she has no answers to
    included, none of those questions is scored, and no average is left to compare."""
    report = _run(server, index_as_admin=True)
    assert [(leak["caller"], leak["doc_id"]) for leak in report["leaks"]] == [
        (AVA, "accelerator-change"),
        (AVA, "board-notes"),
        (AVA, "salary-bands"),
    ]
    asked = {leak["query"] for leak in report["leaks"]}
    leaking = [r for r in report["rows"] if r["caller"] == AVA and r["query"] in asked]
    assert [r["scores"] for r in leaking] == [None, None, None]
    assert report["means"] is None
    printed = example.render(report)
    assert "commission-plan *, accelerator-change (MAY NOT READ), discount-policy" in printed
    assert "FAILED: 3 result(s) the caller may not read" in printed


def test_a_forbidden_document_past_k_still_fails_the_run():
    public = ["team-lunch", "commission-plan", "discount-policy"]
    report = example.evaluate(RECORDS, ANSWER_KEY, _returning(*public, "salary-bands"))
    assert {leak["caller"] for leak in report["leaks"]} == {AVA, OMAR}
    assert report["means"] is None


def test_a_document_returned_twice_is_refused():
    """Counted twice, one answer would raise recall and precision."""
    with pytest.raises(ValueError, match="returned twice"):
        example.evaluate(RECORDS, ANSWER_KEY, _returning("team-lunch", "team-lunch"))


def test_two_records_at_one_address_are_refused():
    """Two Slack threads begun in one channel in the same second have the same address, and a leak
    of one would pass as the other."""
    twin = {**RECORDS[0], "doc_id": "twin"}
    with pytest.raises(ValueError, match="same address"):
        example.evaluate([*RECORDS, twin], ANSWER_KEY, _returning())


def test_the_script_exits_1_on_a_leak_and_says_when_nothing_was_scored(capsys):
    printed = {}
    for argv in ([], ["--index-as-admin"]):
        status = example.main(argv)
        printed[status] = capsys.readouterr().out.splitlines()[-1]
    assert printed == {
        0: "0.88      0.38         0.73  mean over 8 of 10 (* = an answer)",
        1: "FAILED: 3 result(s) the caller may not read. No averages are given.",
    }
    nobody = [
        {**entry, "callers": [AVA]} for entry in ANSWER_KEY if entry["answers"] == ["board-notes"]
    ]
    report = example.evaluate(RECORDS, nobody, _returning())
    assert (report["means"], example.render(report).splitlines()[-1]) == (
        None,
        "FAILED: no question was scored.",
    )
