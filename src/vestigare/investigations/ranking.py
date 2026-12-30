"""BM25 over candidate metadata, local feedback and greedy diversity selection."""

from __future__ import annotations

from collections import Counter
import json
import math
from pathlib import Path
import re

from vestigare.discovery.contracts import RRF_K
from vestigare.investigations.identity import canonical

STOP = set("what why which how did does do in for of the a an from and are is by to on with about".split())


def words(text: str) -> list[str]:
    return [w for w in re.findall(r"[\w]+", text.casefold()) if w not in STOP]


def similarity(path: str, query: list[str], docs: list[Counter]) -> list[float]:
    """Mean pool user-supplied word vectors locally. Never fetch a model."""
    import numpy as np

    vectors = json.loads(Path(path).read_text(encoding="utf8"))

    def vector(tokens: list | Counter) -> np.ndarray | None:
        hits = [vectors[t] for t in tokens if t in vectors]
        if not hits:
            return None
        v = np.mean(hits, axis=0)
        return v / (np.linalg.norm(v) or 1)

    q = vector(query)
    return [float(q @ v) if q is not None and (v := vector(d)) is not None else 0.0 for d in docs]


def rank(papers: list[dict], plan: dict) -> list[dict]:
    if not papers:
        return []
    tokens = words(plan["query"] + " " + (plan.get("measurement") or ""))
    docs = [
        Counter(
            words(
                " ".join(
                    [p["title"]] * 2
                    + [
                        p.get("abstract", ""),
                        " ".join(r.get("passage", {}).get("chunk", "") for r in p["records"]),
                        " ".join((r.get("text") or "")[:32000] for r in p["records"]),
                        " ".join(
                            str(r.get(k) or "")
                            for r in p["records"]
                            for k in ("object", "instrument", "dataset", "software", "method")
                        ),
                    ]
                )
            )
        )
        for p in papers
    ]
    size = len(docs)
    df = Counter(t for d in docs for t in d)
    avg = sum(d.total() for d in docs) / size or 1
    sims = similarity(plan["vectors"], tokens, docs) if plan.get("vectors") else [0.0] * size
    negative = {canonical(i) for i in plan["exclude_similar"]}
    positive = {canonical(i) for i in plan["like"]}
    feedback = Counter()
    for p, d in zip(papers, docs, strict=True):
        if positive.intersection(p["identifiers"]):
            feedback.update(d.keys())
        if negative.intersection(p["identifiers"]):
            feedback.subtract(d.keys())
    for p, d, sim in zip(papers, docs, sims, strict=True):
        bm25 = sum(
            math.log(1 + (size - df[t] + 0.5) / (df[t] + 0.5))
            * d[t]
            * 2.2
            / (d[t] + 1.2 * (0.25 + 0.75 * d.total() / avg))
            for t in set(tokens)
        )
        ranks = [
            min(r.get("provider_rank", 1) for r in p["records"] if r["provider"] == s) for s in p["sources"]
        ]
        rrf = sum(1 / (RRF_K + r) for r in ranks)
        linked = sum(bool(r.get("links") or r.get("measurements")) for r in p["records"])
        methods = bool({"method", "methods", "model", "algorithm", "calibration"} & set(d))
        coverage = len(set(tokens) & d.keys()) / max(len(set(tokens)), 1)
        exact = bool(positive.intersection(p["identifiers"]) or canonical(plan["query"]) in p["identifiers"])
        repository_match = any(
            r.get("provider_id") == plan["query"] and plan["query"].startswith("oai:") for r in p["records"]
        )
        review = p["is_retracted"] or negative.intersection(p["identifiers"])
        p["rejected"] = ("retraction notice" if p["is_retracted"] else "negative example") if review else None
        p["scores"] = dict(
            bm25=round(bm25, 6),
            rrf=round(rrf, 6),
            semantic=sim,
            coverage=coverage,
            relationships=linked,
            method_hint=methods,
            identity="ambiguous" if p["possible_matches"] else "exact" if p["verified"] else "reported",
            publication="retracted" if p["is_retracted"] else p.get("publication_type", "unknown"),
        )
        p["score"] = round(
            bm25
            + coverage
            + sim
            + min(0.5, 0.2 * linked)
            + 4 * rrf
            + 0.15 * methods
            + 2 * exact
            + 0.05 * sum(feedback[t] for t in d) / max(len(d), 1),
            6,
        )
        semantic_hit = any(r.get("passage") for r in p["records"])
        p["relevant"] = bool(
            not review
            and (coverage or exact or repository_match or linked or semantic_hit or sim > 0.5 or not tokens)
        )
        p["selection_reasons"] = [
            f"{len(set(tokens) & d.keys())}/{len(set(tokens))} query terms",
            *([f"{linked} linked source records"] if linked else []),
            *(["Sciverse passage match"] if semantic_hit else []),
            *(["Exact seed identifier"] if exact else []),
            *(["Repository identifier match"] if repository_match else []),
            *([f"Semantic similarity {sim:.3f}"] if sim else []),
            *([p["rejected"]] if review else []),
        ]
        p["selected"] = False
    ordered = sorted(papers, key=lambda p: (p["relevant"], p["score"]), reverse=True)
    chosen = []
    seen_authors, seen_sources = set(), set()
    pool = [p for p in ordered if not p["rejected"] and p["relevant"]]
    for _ in range(min(plan["select"], len(pool))):

        def bonus(paper: dict) -> float:
            return 0.2 * bool(set(paper["authors"]) - seen_authors) + 0.1 * bool(
                set(paper["sources"]) - seen_sources
            )

        best = max(pool, key=lambda p: p["score"] + bonus(p))
        best["selected"] = True
        best["scores"].update(
            independence_hint=not bool(seen_authors.intersection(best["authors"]))
            if best["authors"]
            else None,
            novelty_bonus=round(bonus(best), 3),
        )
        if best["scores"]["independence_hint"]:
            best["selection_reasons"].append("No author overlap with earlier selections")
        seen_authors.update(best["authors"])
        seen_sources.update(best["sources"])
        chosen.append(best)
        pool.remove(best)
    return chosen + [p for p in ordered if not p["selected"]]
