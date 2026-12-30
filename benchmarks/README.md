# Missed-paper benchmark

Run `uv run --no-sync python benchmarks/evaluate.py` offline. The paired
evaluation covers 100 hand-written questions in ten groups. Each has a
positive reference checked against public [arXiv metadata](https://info.arxiv.org/help/api/index.html).
The DOI and preprint ID of a positive count as alternatives. A few papers
have more than one question. Other relevant papers may be unlabelled.
These are discovery probes, unsuitable for evaluating scientific conclusions.

The December 2026 snapshot uses the first 20 results per original query
from public arXiv and [Crossref](https://www.crossref.org/documentation/retrieve-metadata/rest-api/).
The collector retains just DOI, arXiv ID, title, year, latency and error
class. Author names, abstracts, credentials and private queries are excluded.
Crossref collection used the repaired field selector. Counts in the report
refer to the snapshot and exclude exploratory calls, retries and failed
configuration probes.

The baseline replays the existing `paper search` RRF projection on these
fields. The second ranking uses the same windows and the new scoring
function. The source-removal rows rerank after dropping each source.
Neither score includes expansions, paid providers, authenticated catalogs,
full text, external vectors or citation traversal. Binary recall at 20 and
discounted gain at 10 use the first match per question. The miss list
identifies one-based question positions where both requests succeeded but
RRF missed the reference. Null metrics indicate missing judgements.
No new provider should become a default on the basis of this snapshot.

To collect another public snapshot, use a separate checkout, move the two
JSONL files aside and run `uv run --no-sync python benchmarks/collect.py`.
This makes up to 200 rate-spaced remote requests. With existing files it
reuses successful rows and retries errors. Review receipts before committing
them. Do not use this collector for confidential questions.

To evaluate another provider against a private run without sending data,
create a local labels file with one identifier per relevant work and optional
pairs of identifiers that must remain separate.

```json
{"relevant":["10.5555/outer"],"distinct":[["10.5555/outer","10.5555/inner"]]}
```

Run `uv run --no-sync python benchmarks/audit.py RUN_ID labels.json --project PATH`.
The audit reports provider contributions, overlap, known merge errors,
latencies, failures, request and cost totals, inspected text and traceable
passages. The removal experiment measures the effect on ranking of omitting
a provider's records. It cannot simulate different planner choices or
measure access to papers that were never requested.

## First recorded comparison

The [saved result](baseline.json) includes 100 queries per service. arXiv
returned 53 records and had one transport failure. Crossref returned 2,000
records with no transport failures. The sparse results reflect, in part, the
original arXiv adapter's strict conjunction of natural-language terms.

| Ranking on the recorded windows | Recall@20 | NDCG@10 |
|---|---:|---:|
| Previous reciprocal rank fusion | 0.18 | 0.1044 |
| New ranking | 0.18 | 0.1149 |
| New ranking without arXiv | 0.17 | 0.1099 |
| New ranking without Crossref | 0.01 | 0.0100 |

Recall on these questions falls short of the proposed 0.85 goal. Neither
reranking nor source removal can recover a paper absent from both windows.
Evaluate additional providers and less restrictive query variants on fresh
questions before changing defaults.

A separate live installation check used the following bounded public query.

```bash
vestigare research "WASP-12 b" --online --provider exoplanet --provider spectra \
  --depth quick --max-requests 2 --max-candidates 10 --measurement "orbital period" \
  --detail compact --json
```

Both requests completed. The local run retained ten candidate identities,
83 catalog values, including seven orbital periods, and no inspected full
texts. Its status was partial. These changing archive results are excluded
from the paired ranking experiment.
