"""Offline, paired source-removal evaluation on public title/ID receipts."""

from __future__ import annotations

from collections import Counter
from itertools import chain
import json
import math
from pathlib import Path
from statistics import mean

from vestigare.discovery.projection import _project
from vestigare.investigations.identity import merge, canonical
from vestigare.investigations.planning import make_plan
from vestigare.investigations.ranking import rank

ROOT = Path(__file__).parent


def gain(papers: list[dict], gold: set[str]) -> tuple[int, float]:
    for i, p in enumerate(papers[:20]):
        if gold.intersection(p["identifiers"]):
            return 1, 1 / math.log2(i + 2) if i < 10 else 0
    return 0, 0


def baseline(rows: dict) -> list[dict]:
    # Restore only the fields captured by collect.py and run the original RRF projection.
    providers = {}
    for name, batch in rows.items():
        if name == "arxiv":
            body = {
                "docs": [dict(id=r["arxiv_id"], doi=r["doi"], title=r["title"], year=r["year"]) for r in batch]
            }
        else:
            body = {
                "results": [
                    {"DOI": r["doi"], "title": [r["title"]], "issued": {"date-parts": [[r["year"]]]}}
                    for r in batch
                ]
            }
        providers[name] = {"status": "completed", "response": body}
    manifest = dict(
        request={"providers": list(rows), "query": ""}, providers=providers, created_at="", updated_at=""
    )
    papers = _project(manifest, ROOT)["papers"]
    return [{"identifiers": [canonical(v) for v in (p.get("doi"), p.get("arxiv_id")) if v]} for p in papers]


def evaluate() -> dict:
    questions = json.loads((ROOT / "questions.json").read_text(encoding="utf8"))
    assert len({q["query"] for q in questions}) >= 100
    logs, stats = {}, {}
    for name in ("arxiv", "crossref"):
        logs[name] = {
            r["query"]: r
            for r in map(json.loads, (ROOT / f"{name}.jsonl").read_text(encoding="utf8").splitlines())
        }
        records = list(logs[name].values())
        assert len(records) == len(questions), "Incomplete public benchmark"
        stats[name] = {
            "requests": len(records),
            "usd": 0,
            "mean_ms": round(mean(row["ms"] for row in records)),
            "failures": sum(bool(row["error"]) for row in records),
            "missing_title_or_year": sum(
                not title or not year for row in records for _, _, title, year in row["rows"]
            ),
            "records": sum(len(row["rows"]) for row in records),
            "unique_relevant": 0,
            "full_text_availability": None,
            "incorrect_matches": None,
        }
    metrics = {"rrf": [], "ranked": [], **{"without_" + name: [] for name in logs}}
    missed = []
    overlap = 0
    for n, q in enumerate(questions, 1):
        gold = {canonical(v) for v in (q["arxiv"], q["doi"]) if v}
        rows = {}
        plan = make_plan(q["query"], online=False, providers=list(logs))
        for name, log in logs.items():
            rows[name] = [
                dict(
                    provider=name,
                    doi=doi.lower() if doi else None,
                    arxiv_id=arxiv,
                    title=title,
                    provider_rank=i,
                    year=year,
                )
                for i, (doi, arxiv, title, year) in enumerate(log[q["query"]]["rows"], 1)
            ]
        metrics["rrf"].append(gain(baseline(rows), gold))
        if not metrics["rrf"][-1][0] and not any(log[q["query"]]["error"] for log in logs.values()):
            missed.append(n)
        ranked = rank(merge(list(chain.from_iterable(rows.values()))), plan)
        metrics["ranked"].append(gain(ranked, gold))
        overlap += sum(len(p["sources"]) > 1 for p in ranked)
        for name in logs:
            rest = merge([r for source, batch in rows.items() if source != name for r in batch])
            metrics["without_" + name].append(gain(rank(rest, plan), gold))
            if gain(merge(rows[name]), gold)[0] and not gain(rest, gold)[0]:
                stats[name]["unique_relevant"] += 1
    return {
        "questions": len(questions),
        "categories": dict(Counter(q["category"] for q in questions)),
        "metrics": {
            key: dict(recall_at_20=mean(r for r, _ in values), ndcg_at_10=round(mean(d for _, d in values), 5))
            for key, values in metrics.items()
        },
        "sources": stats,
        "overlapping_records": overlap,
        "baseline_misses_one_based": missed,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail on a drop from the recorded ranking.")
    report = evaluate()
    print(json.dumps(report, indent=2))
    if parser.parse_args().check:
        expected = json.loads((ROOT / "baseline.json").read_text(encoding="utf8"))
        for metric, floor in expected["metrics"]["ranked"].items():
            if report["metrics"]["ranked"][metric] < floor:
                raise SystemExit(f"Regression in {metric}")
