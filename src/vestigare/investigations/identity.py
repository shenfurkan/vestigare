"""Conservative grouping across catalogs. Fuzzy similarities are review suggestions."""

from __future__ import annotations

from collections import defaultdict
import re

from vestigare.documents.encoding import digest, encode
from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.identifiers.canonical import canonical
from vestigare.identifiers.doi import DOI_PATTERN


def identifiers(row: dict) -> list[str]:
    ids = []
    for key in ("doi", "bibcode", "arxiv_id", "pmid", "pmcid", "openalex", "s2", "ascl"):
        if value := row.get(key):
            prefix = "arxiv" if key == "arxiv_id" else key
            identifier = canonical(str(value))
            if not identifier.startswith(prefix + ":"):
                identifier = canonical(f"{prefix}:{value}")
            if key == "doi" and not DOI_PATTERN.fullmatch(identifier.removeprefix("doi:")):
                continue
            ids.append(identifier)
    if row.get("doi") and (preprint := extract_arxiv_id(row["doi"])):
        ids.append(canonical(preprint))
    if row.get("provider") == "sciverse" and row.get("content_id"):
        ids.append("sciverse:" + row["content_id"])
    if not ids:
        provider_id = row.get("provider_id") or digest(encode(row))[:20]
        ids.append(f"{row['provider']}:{provider_id}")
    return list(dict.fromkeys(ids))


def merge(rows: list[dict]) -> list[dict]:
    groups: list[dict] = []
    lookup = defaultdict(set)
    # Join a record carrying both a DOI and preprint ID before single-ID rows.
    for row in sorted(rows, key=lambda r: -len(identifiers(r))):
        ids = identifiers(row)
        matches = set().union(*(lookup[i] for i in ids))
        valid = []
        for ix in matches:
            known = groups[ix]["identifiers"]
            if all(
                not any(
                    not i.startswith("sciverse:") and v.split(":")[0] == i.split(":")[0] and v != i
                    for v in known
                )
                for i in ids
            ):
                valid.append(ix)
        if len(valid) == 1:
            idx = valid[0]
            paper = groups[idx]
        else:
            idx = len(groups)
            key = ids[0]
            if lookup[key]:
                key += "#" + digest(encode(ids))[:10]
            paper = {
                "id": key,
                "identifiers": [],
                "records": [],
                "sources": [],
                "title": "",
                "year": None,
                "authors": [],
                "doi": None,
                "claim_eligible": False,
                "is_retracted": None,
                "verified": False,
                "possible_matches": [groups[i]["id"] for i in sorted(matches)],
            }
            groups.append(paper)
        for i in ids:
            lookup[i].add(idx)
            if i not in paper["identifiers"]:
                paper["identifiers"].append(i)
        paper["records"].append(row)
        if row["provider"] not in paper["sources"]:
            paper["sources"].append(row["provider"])
        for field in ("title", "year", "authors", "doi", "abstract", "venue", "publication_type"):
            if not paper.get(field) and row.get(field):
                paper[field] = row[field]
        if row.get("is_retracted") is True or paper["is_retracted"] is None:
            paper["is_retracted"] = row.get("is_retracted")
        if row.get("verified"):
            paper["verified"] = True
    titles = defaultdict(list)
    for p in groups:
        title = re.sub(r"\W+", "", p["title"].casefold())
        if title and p["authors"] and p["year"]:
            key = (title, p["authors"][0].casefold(), p["year"], p.get("venue"))
            for previous in titles[key]:
                previous["possible_matches"].append(p["id"])
                p["possible_matches"].append(previous["id"])
            titles[key].append(p)
    return groups


def graph(papers: list[dict], evidence: list[dict], measurements: list[dict]) -> list[dict]:
    edges = {}

    def add(src: str, rel: str, dst: str, origin: str, verified: bool = False) -> None:
        if src and dst and src != dst:
            edges[src, rel, dst, origin] = dict(
                source=src,
                relation=rel,
                target=dst,
                origin=origin,
                verified=verified,
                confidence=1.0 if verified else 0.5,
            )

    for p in papers:
        key = p["id"]
        for r in p["records"]:
            source = r["provider"]
            for a in r.get("authors") or []:
                add(
                    key,
                    "authored_by",
                    canonical(a) if canonical(a).startswith("orcid:") else "author:" + a,
                    source,
                )
            for item in r.get("links", []):
                target = canonical(item["target"])
                src, dst = (target, key) if item.get("reverse") else (key, target)
                add(src, item["relation"], dst, source, item.get("verified", False))
            for field, relation in (
                ("dataset", "uses"),
                ("object", "analyzes"),
                ("instrument", "observed_with"),
                ("software", "uses"),
                ("method", "implements"),
            ):
                if value := r.get(field):
                    add(key, relation, f"{field}:{value}", source)
            if r.get("arxiv_id") and p.get("doi"):
                add("doi:" + p["doi"], "has_version", canonical(r["arxiv_id"]), source)
    for e in evidence:
        if e["kind"] in ("full_text", "sciverse_context"):
            add(e["paper"], "has_evidence", e["id"], e["source"], True)
        else:
            add(e["paper"], e["kind"], e["id"], e["source"])
    for m in measurements:
        add(m["paper"], "reports", m["id"], m["source"], m["kind"] == "catalog")
    return list(edges.values())
