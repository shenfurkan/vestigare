"""Extract inspectable passages and candidates. No automatic unit averaging."""

from __future__ import annotations

import csv
from io import StringIO
from itertools import chain, islice
import json
from pathlib import Path
import re

from vestigare.identifiers.doi import DOI_PATTERN
from vestigare.investigations.storage import digest, encode
from vestigare.investigations.ranking import words

LABELS = {
    "objective": r"aim|objective|investigate|purpose",
    "method": r"method|model|fit|analysis|pipeline|using",
    "dataset": r"data|survey|observation|catalog",
    "equation": r"equation|=|\\frac",
    "assumption": r"assum|prior|fixed|adopt",
    "result": r"result|find|measure|conclud|report",
    "limitation": r"limit|bias|uncertain|caution|systematic|degeneracy",
    "table": r"table\b|\|",
    "figure": r"fig(?:ure)?\.?\s*\d",
    "qualification": r"disagree|contradict|null result|reanalys|failed to|inconsistent|erratum",
}
QUANTITIES = {
    "period derivative": ["period derivative", "orbital decay rate", "dP/dt", "Pdot", "Ṗ", "Ṗ", r"\dot{P}"],
    "orbital period": ["orbital period", "P_orb", "P_{orb}"],
    "stellar mass": ["stellar mass", "M_star", "M⋆"],
    "stellar radius": ["stellar radius", "R_star", "R⋆"],
    "planet radius": ["planet radius", "planetary radius", "Rp", "R_p"],
}
NUMBER = r"[+\-−]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+\-]?\d+)?"
VALUE = re.compile(
    rf"(?P<value>{NUMBER})\s*(?P<err>(?:±|\+/-|\\pm)\s*{NUMBER}|\(\d+\)|\+[\d.]+\s*[-−][\d.]+)?"
    r"\s*(?P<unit>(?:ms|s|sec|days?|d|yr|years?|K|dex|deg|au|km|m|M_sun|R_sun|R_J|M_J)"
    r"(?:\s*(?:/|per\s+|\s+)(?:yr|year|day|s|sec)(?:\^?[-−]1|⁻¹)?)?\b)?",
    re.IGNORECASE,
)


def bibliography(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf8")
    entries = re.split(r"(?m)^\s*@\w+\s*[{(]", text)[1:] or [text]
    rows = []
    for entry in entries:
        fields = dict(re.findall(r'(?i)\b(doi|eprint|title|year|author|bibcode)\s*=\s*[{"]([^}"]+)', entry))
        fields = {k.lower(): v.strip() for k, v in fields.items()}
        if fields:
            rows.append(
                dict(
                    doi=fields.get("doi"),
                    arxiv_id=fields.get("eprint"),
                    bibcode=fields.get("bibcode"),
                    title=fields.get("title"),
                    authors=fields.get("author", "").split(" and ") if fields.get("author") else [],
                    year=int(fields["year"]) if fields.get("year", "").isdigit() else None,
                )
            )
        else:
            rows.extend({"doi": m[0]} for m in DOI_PATTERN.finditer(entry))
    if not rows:
        raise ValueError("No bibliography entries found")
    return rows


def local_rows(path: Path) -> list[dict]:
    suffix = path.suffix.lower()
    if suffix == ".xml":
        from vestigare.providers.repositories import oai_records

        return oai_records(path.read_bytes())
    if suffix == ".bib":
        return bibliography(path)
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf8"))
        return data["papers"] if isinstance(data, dict) else data
    if suffix == ".jsonl":
        return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line.strip()]
    if suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    if suffix == ".pdf":
        from pdfminer.high_level import extract_text

        text = extract_text(path)
    elif suffix in (".md", ".txt", ".tex"):
        text = path.read_text(encoding="utf8")
    else:
        raise ValueError("Unsupported source type")
    doi = re.search(r"(?im)^\s*(?:doi:\s*|https?://doi.org/)(10\.\S+)", text[:1200])
    return [
        {
            "title": next((s.strip("# ") for s in text.splitlines() if s.strip()), path.stem)[:300],
            "doi": doi[1] if doi else None,
            "text": text,
            "provider_id": digest(text.encode()),
        }
    ]


def extract(papers: list[dict], plan: dict) -> tuple[list, list, list]:
    evidence, measurements, disagreements = [], [], []
    quantity = plan.get("measurement")
    terms = words(plan["query"])
    names = QUANTITIES.get((quantity or "").lower(), [quantity] if quantity else [])
    markers = sorted(names or [s for entries in QUANTITIES.values() for s in entries], key=len, reverse=True)
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, markers)) + r")(?!\w)", re.IGNORECASE)
    inspected = 0
    seen = set()
    for paper in papers:
        key = paper["id"]
        paper["read"] = False
        for r in paper["records"]:
            source = r.get("location", r["provider"])
            for m in r.get("measurements", []):
                measurements.append({**m, "paper": key, "kind": "catalog"})
            body = r.pop("text", None)
            if not paper["selected"]:
                continue
            if hit := r.get("passage"):
                text = hit.get("context") or hit["chunk"]
                identity = digest(encode([hit["doc_id"], hit["offset"], text]))
                if text and (key, identity) not in seen:
                    seen.add((key, identity))
                    evidence.append(
                        dict(
                            id=f"passage:{key}:{identity[:16]}",
                            paper=key,
                            kind="sciverse_context" if hit.get("context") else "sciverse_lead",
                            source="sciverse",
                            doc_id=hit["doc_id"],
                            page_no=hit.get("page_no"),
                            file=hit.get("file"),
                            offset=hit["offset"],
                            next_offset=hit.get("next_offset"),
                            more=hit.get("more"),
                            cursor_verified=hit.get("cursor_verified", False),
                            score=hit.get("score"),
                            sha256=digest(text.encode()),
                            text=text,
                            claim_eligible=False,
                        )
                    )
            if body and inspected < plan["limits"]["full_text"]:
                kind = "full_text"
                inspected += 1
                paper["read"] = True
            else:
                kind, body = "abstract_lead", r.get("abstract")
            if not body:
                continue
            checksum = digest(body.encode())
            if (key, checksum) in seen:
                continue
            seen.add((key, checksum))
            count = 0
            # Look for the requested quantity first, even after many pages of methods.
            windows = re.compile(r"[^\n\r]{1,1200}")
            priority = list(islice((m for m in windows.finditer(body) if pattern.search(m[0])), 40))
            positions = {m.start() for m in priority}

            for match in chain(priority, (m for m in windows.finditer(body) if m.start() not in positions)):
                line = match[0]
                labels = [name for name, regex in LABELS.items() if re.search(regex, line, re.IGNORECASE)]
                marker = pattern.search(line)
                if not marker and not labels and not set(terms).intersection(words(line)):
                    continue
                passage = dict(
                    id=f"passage:{key}:{checksum[:12]}:{match.start()}",
                    paper=key,
                    source=source,
                    sha256=checksum,
                    kind=kind,
                    text=line,
                    start=match.start(),
                    end=match.end(),
                    line=body.count("\n", 0, match.start()) + 1,
                    labels=labels,
                    context=body[max(0, match.start() - 100) : match.end() + 100],
                    method="regex-v1",
                    claim_eligible=False,
                )
                evidence.append(passage)
                count += 1
                if marker and (number := VALUE.search(line, marker.end(), marker.end() + 100)):
                    name = quantity or next(
                        k
                        for k, names in QUANTITIES.items()
                        if marker[0] in names or marker[0].lower() in [n.lower() for n in names]
                    )
                    measurements.append(
                        dict(
                            paper=key,
                            kind=kind,
                            quantity=name,
                            object=r.get("object") or plan.get("object_name"),
                            value=number["value"],
                            unit=number["unit"],
                            uncertainty=number["err"],
                            location=passage["id"],
                            source=source,
                            method="nearby notation regex-v1",
                            assumptions=line,
                        )
                    )
                if count >= 40:
                    break
        paper["scores"]["evidence"] = "inspected" if paper["read"] else "unavailable or uninspected"
    by_quantity = {}
    for m in measurements:
        m["id"] = "measurement:" + digest(encode(m))[:20]
        by_quantity.setdefault((m["quantity"], m.get("object")), []).append(m)
    for (name, obj), items in by_quantity.items():
        if len({(m.get("value"), m.get("unit")) for m in items}) > 1:
            disagreements.append(
                {
                    "quantity": name,
                    "object": obj,
                    "measurements": [m["id"] for m in items],
                    "status": "unresolved",
                    "reason": "Check definitions, units, errors, samples and assumptions before comparison.",
                }
            )
    return evidence, measurements, disagreements


def bibtex(papers: list[dict]) -> str:
    out = []
    for i, p in enumerate(papers, 1):
        fields = {
            "title": p["title"],
            "author": " and ".join(p["authors"]),
            "year": p["year"],
            "doi": p["doi"],
            "journal": p.get("venue"),
            "note": p["id"],
        }
        out.append(f"@misc{{vestigare{i},")
        for name, value in fields.items():
            if value:
                clean = re.sub(r"[{}\\\r\n]", " ", str(value))
                clean = re.sub(r"([%&#_$])", r"\\\1", clean) if name != "doi" else clean
                out.append(f"  {name} = {{{clean}}},")
        out.append("}\n")
    return "\n".join(out)


def dossier(result: dict) -> dict[str, bytes]:
    papers = result["papers"]
    summary = [
        f"# {result['query']}",
        "",
        f"Run {result['run_id']} ({result['status']})",
        "",
        "## Selected works",
        "",
    ]
    for p in papers:
        if p["selected"]:
            summary.append(
                f"- {p['title'] or p['id']} ({p['id']}) · "
                f"identity {'verified' if p['verified'] else 'unverified'} · "
                f"{'source inspected' if p['read'] else 'no full text inspected'}"
            )
    summary.extend(
        [
            "",
            "## Evidence to inspect",
            "",
            "Metadata and abstract leads cannot establish a finding. Check the original passages.",
        ]
    )
    summary.extend(
        f"- {e['text'][:220]} [{e['id']}]"
        for e in result["evidence"]
        if e["kind"] in ("full_text", "sciverse_context")
    )
    gaps = ["# Coverage gaps", "", *["- " + s for s in result["gaps"]], "", "## Next steps", ""]
    gaps.extend(f"- {a['action']} — {a['reason']}" for a in result["next_actions"])
    differences = ["# Unresolved measurement differences", "", "No values have been combined."]
    differences.extend(
        f"- {d['quantity']} ({d['object']}) — {d['reason']} {', '.join(d['measurements'])}"
        for d in result["disagreements"]
    )
    stream = StringIO()
    writer = csv.DictWriter(
        stream,
        fieldnames=[
            "id",
            "paper",
            "kind",
            "quantity",
            "value",
            "unit",
            "uncertainty",
            "object",
            "limit",
            "source",
            "location",
            "reference",
            "method",
            "assumptions",
        ],
    )
    writer.writeheader()
    for item in result["measurements"]:
        writer.writerow(
            {
                k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                for k, v in item.items()
                if k in writer.fieldnames
            }
        )
    return {
        "result.json": encode(result),
        "summary.md": "\n".join(summary).encode(),
        "research_plan.json": encode(result["plan"]),
        "papers.json": encode(papers),
        "references.bib": bibtex(papers).encode(),
        "measurements.csv": stream.getvalue().encode(),
        "coverage.json": encode(result["coverage"]),
        "citation_graph.json": encode(result["graph"]),
        "research_gaps.md": "\n".join(gaps).encode(),
        "disagreements.md": "\n".join(differences).encode(),
        **{f"{k}.jsonl": b"".join(encode(v) + b"\n" for v in result[k]) for k in ("evidence", "decisions")},
    }
