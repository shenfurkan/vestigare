"""Offline provider and evidence checks for one detailed research result."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from vestigare.investigations.identity import canonical, merge
from vestigare.investigations.ranking import rank
from vestigare.investigations.storage import Project, digest


def audit(workspace: Project, run_id: str, labels: dict) -> dict:
    run = workspace.load(run_id)
    docs = {
        (d["id"], digest(d["text"].encode())): d["text"]
        for d in json.loads(workspace.read(run_id, "sources.json"))
    }
    evidence = [e for e in run["evidence"] if e["kind"] == "full_text"]
    traceable = sum(
        (e["paper"], e["sha256"]) in docs and docs[e["paper"], e["sha256"]][e["start"] : e["end"]] == e["text"]
        for e in evidence
    )
    relevant = {canonical(key) for key in labels["relevant"]}
    if not relevant:
        raise ValueError("Expected at least one known relevant publication")
    distinct = [set(map(canonical, pair)) for pair in labels.get("distinct", [])]
    papers = run["papers"]
    records = [record for paper in papers for record in paper["records"]]

    def scores(batch: list[dict]) -> dict:
        gains = []
        unseen = relevant.copy()
        for p in batch[:20]:
            overlap = unseen.intersection(p["identifiers"])
            gains.append(int(bool(overlap)))
            unseen -= overlap
        dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains[:10]))
        ideal = sum(1 / math.log2(i + 2) for i in range(min(len(relevant), 10)))
        return {"recall_at_20": sum(gains) / len(relevant), "ndcg_at_10": dcg / ideal}

    report = {}
    for name in sorted({d["provider"] for d in run["decisions"]} - {"planner"}):
        decisions = [d for d in run["decisions"] if d["provider"] == name]
        contributed = [p for p in papers if name in p["sources"]]
        removed = [r for r in records if r["provider"] != name]
        report[name] = {
            "requests": run["usage"]["providers"].get(name, 0),
            "cost_usd": sum(d.get("cost", 0) for d in decisions),
            "latency_ms": sum(d.get("latency_ms", 0) for d in decisions),
            "failures": sum(d["status"] == "failed" for d in decisions),
            "skipped": sum(d["status"] == "skipped" for d in decisions),
            "unique_relevant": sum(
                len(p["sources"]) == 1 and bool(relevant.intersection(p["identifiers"])) for p in contributed
            ),
            "overlap": sum(len(p["sources"]) > 1 for p in contributed),
            "missing_title_or_year": sum(
                not r.get("title") or not r.get("year") for r in records if r["provider"] == name
            ),
            "works_with_inspected_text": sum(p["read"] for p in contributed),
            "known_bad_merges": sum(
                any(pair.issubset(p["identifiers"]) for pair in distinct) for p in contributed
            )
            if distinct
            else None,
            "without_provider": scores(rank(merge(removed), run["plan"])),
        }
    return {
        "run": run_id,
        "ranking": scores(papers),
        "providers": report,
        "passages": len(evidence),
        "traceable": traceable,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("labels", type=Path)
    parser.add_argument("--project", type=Path, default=Path("."))
    args = parser.parse_args()
    print(
        json.dumps(
            audit(Project(args.project), args.run_id, json.loads(args.labels.read_text(encoding="utf8"))),
            indent=2,
        )
    )
