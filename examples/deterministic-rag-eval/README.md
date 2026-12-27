# Deterministic RAG evaluation

Score a retriever against documents known to answer each question, get the same numbers on every
run, and fail it outright when it returns a document its caller may not read. No API key, no hosted
model, no network beyond the server the script starts.

```bash
pip install -e ".[eval]"                                     # slack_sdk and boto3
python examples/deterministic-rag-eval/run.py
python examples/deterministic-rag-eval/run.py --index-as-admin    # must fail
python -m pytest tests/test_deterministic_rag_eval.py            # with the `dev` extra
```

| File | What it is |
|---|---|
| `corpus.jsonl` | Eleven invented documents a sales team would have, in Slack and S3. Three of them carry `readers`, so not everyone may read them |
| `answer_key.jsonl` | Each question, the documents that answer it, and who asks |
| `run.py` | Crawl, index, ask, score |

`run.py` crawls both sources through `slack_sdk` and `boto3` as each caller, indexes what that
caller could read with a BM25 of about thirty lines, and returns up to three documents per question.
To score your own retriever, pass `evaluate()` any function that takes a caller and a question and
returns documents.

## What the numbers count

- **recall@3**: answers among the three returned, over the answers this caller may read.
- **precision@3**: answers among the three returned, over 3, even when fewer came back. A question
  with one answer cannot score above 0.33.
- **RR**: one over the rank of the first answer, 0 when none came back. Its mean is MRR.

The same question has a different gold set for each caller. "What is the commission accelerator
above quota?" has two answers for Omar, and one for Ava, who may not read the message saying it is
about to change. When a caller may read none of the answers there is nothing to find: the question
is not scored for them and stays out of the averages, and what came back is still checked.

A document its caller may not read fails the run: exit status 1, and no averages, so a leak cannot
pass as a slightly lower score. Which documents those are is read off `readers` in the corpus, not
asked of the server. `--index-as-admin` shows it, building the index as a pipeline with one service
account does.

The bundled retriever is a baseline that matches words: the policy says "discount", so "Who has to
agree to a 30% price cut?" scores 0. `tests/test_deterministic_rag_eval.py` holds every score,
with its arithmetic.

## What the determinism rests on

- Ids and timestamps are derived from what the corpus states (a document's own key, a channel's
  name, an author's address), so a document keeps its id across runs, pages and imports.
- A response is synthesized from the record you loaded, so a score moves only when the corpus, the
  answer key or the retriever does.
- Paging is stable: a crawl of one item per page reads the same documents, in the same order, as a
  crawl of a hundred.
- Access is stated in the corpus, so each caller's gold set is computed rather than guessed.
- Documents with equal BM25 scores are ordered by address.

## Where it stops

- It covers retrieval. An LLM judge grading a generated answer can score the same answer
  differently on another day, so nothing here is graded by a model.
- A hosted embedding model or an approximate index brings its own variation. Swap one in and the
  corpus and the gold sets still hold still; the ranking may not.
- `may_read` reads `readers`, and there only users written `user:<email>`, as this corpus writes
  them. Extend it before loading a corpus that sets `visibility`: a private record that leaked would
  pass.
- Eleven documents show how the scoring works. They do not say how a retriever does on yours.
