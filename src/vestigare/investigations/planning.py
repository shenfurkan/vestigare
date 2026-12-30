"""Deterministic query planning. Additional services require explicit selection."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import math
from pathlib import Path
import re

from vestigare.config import load_config
from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.investigations.identity import canonical
from vestigare.investigations.ranking import words
from vestigare.providers.research import PROVIDERS, SEARCH, readiness
from vestigare.providers.repositories import OAI

BUDGETS = {
    "quick": (10, 50, 3),
    "standard": (40, 200, 10),
    "deep": (120, 500, 30),
    "comprehensive": (400, 2000, 100),
}
TERMS = {
    "stellar contamination": [
        "stellar heterogeneity",
        "unocculted starspots",
        "photospheric inhomogeneities",
        "transit light source effect",
        "chromatic stellar activity",
    ],
    "orbital decay": ["tidal dissipation", "period derivative", "transit timing variations"],
    "hot jupiters": ["short-period gas giants", "close-in giant planets"],
    "period derivative": ["dP/dt", "Pdot", "orbital decay rate"],
}
CHALLENGES = (
    "systematic errors",
    "independent validation",
    "alternative models",
    "null results",
    "reanalysis",
    "bias and degeneracy",
    "selection effects",
    "correction erratum",
    "failed replication",
    "sensitivity analysis",
)
MODES = ("topic", "object", "dataset", "instrument", "software", "project", "repository")
BRANCHES = ("terminology", "challenge", "citations", "recent", "pages", "aliases", "verification", "reading")
OBJECT = re.compile(
    r"\b(?:WASP|KELT|HAT-P|Kepler|TOI|TRAPPIST|K2|HD|GJ|LHS|NGC|M)[- ]?\d+(?:\.\d+)?(?:\s?[b-j]\b)?",
    re.IGNORECASE,
)


def make_plan(
    query: str = "",
    *,
    depth: str = "standard",
    providers: list | tuple = (),
    online: bool | None = None,
    mineru_fallback: bool = False,
    include_shadow: bool | None = None,
    kind: str = "topic",
    measurement: str | None = None,
    object_name: str | None = None,
    like: tuple = (),
    exclude_similar: tuple = (),
    bibliography: str | None = None,
    source: tuple = (),
    disable: tuple = (),
    year_from: int | None = None,
    year_to: int | None = None,
    max_requests: int | None = None,
    max_candidates: int | None = None,
    max_full_text: int | None = None,
    max_seconds: float = 180,
    max_cost: float = 0,
    max_storage: int = 100_000_000,
    provider_limit: int | None = None,
    select: int = 20,
    vectors: str | None = None,
    model: str | None = None,
    ads_operator: str | None = None,
) -> dict:
    query = (query or "").strip()
    if vectors:
        if not importlib.util.find_spec("numpy"):
            raise ValueError("Local vectors require the semantic extra")
        if not Path(vectors).is_file():
            raise ValueError("Word-vector file missing")
    if model:
        if not importlib.util.find_spec("httpx"):
            raise ValueError("Local model planning requires the model extra")
    if not (query or bibliography or like):
        raise ValueError("Provide a question, bibliography or positive example")
    if depth not in BUDGETS or kind not in MODES or set(disable) - set(BRANCHES):
        raise ValueError("Unknown depth, discovery strategy or disabled branch")
    if ads_operator and ads_operator not in ("useful", "instructive", "reviews", "trending", "similar"):
        raise ValueError("Unsupported ADS operator")
    if any(y is not None and (type(y) is not int or not 1 <= y <= 9999) for y in (year_from, year_to)):
        raise ValueError("Invalid publication year")
    if year_from and year_to and year_from > year_to:
        raise ValueError("Invalid publication range")
    if online is None:
        online = load_config().get("research_online") is True
    if type(mineru_fallback) is not bool:
        raise ValueError("mineru_fallback must be boolean")
    if include_shadow is None:
        include_shadow = not load_config().get("oa_only", False)
    if type(include_shadow) is not bool:
        raise ValueError("include_shadow must be boolean")
    if type(online) is not bool:
        raise ValueError("online must be boolean")
    if any(not isinstance(v, str) for v in (*like, *exclude_similar)):
        raise ValueError("Examples require string identifiers")
    if not providers:
        available = readiness()
        providers = [k for k in ("ads", "sciverse", "arxiv", "crossref") if available[k]["available"]]
    if not include_shadow and "annas_archive" in providers:
        raise ValueError("Anna's Archive search conflicts with the open-access-only setting")
    if set(providers) - set(PROVIDERS):
        raise ValueError("Unknown provider")
    limits = dict(zip(("requests", "candidates", "full_text"), BUDGETS[depth], strict=True))
    for name, override in (
        ("requests", max_requests),
        ("candidates", max_candidates),
        ("full_text", max_full_text),
    ):
        if override is not None:
            limits[name] = override
    limits.update(
        provider=provider_limit if provider_limit is not None else limits["requests"], storage=max_storage
    )
    if any(type(v) is not int or v < 0 for v in limits.values()) or type(select) is not int or select < 1:
        raise ValueError("Expected nonnegative integer limits and positive selection size")
    if not all(math.isfinite(v) and v >= 0 for v in (max_seconds, max_cost)):
        raise ValueError("Time and cost limits must be finite and nonnegative")
    limits.update(seconds=max_seconds, cost=max_cost)
    if not object_name and (match := OBJECT.search(query)):
        object_name = match[0]
    if kind == "object":
        object_name = query
    if kind == "topic" and re.search(
        r"\b(emcee|batman|rebound|astropy|ascl:\d+\.\d+)\b", query, re.IGNORECASE
    ):
        kind = "software"
    return dict(
        query=query,
        kind=kind,
        object_name=object_name,
        measurement=measurement,
        online=online,
        mineru_fallback=mineru_fallback and online,
        include_shadow=include_shadow and online and limits["full_text"] > 0 and "reading" not in disable,
        depth=depth,
        limits=limits,
        providers=list(dict.fromkeys(providers)),
        select=select,
        year_from=year_from,
        year_to=year_to,
        disable=list(disable),
        like=list(like),
        exclude_similar=list(exclude_similar),
        ads_operator=ads_operator,
        bibliography=str(Path(bibliography).resolve()) if bibliography else None,
        source=[str(Path(p).resolve()) for p in source],
        vectors=str(Path(vectors).resolve()) if vectors else None,
        model=model,
    )


def task(provider: str, op: str, query: str, reason: str, **kwargs: object) -> dict:
    return dict(provider=provider, op=op, query=query, reason=reason, **kwargs)


def recommendations(plan: dict) -> list[dict]:
    if plan["like"] and "recommendations" in plan["providers"]:
        return [
            task(
                "recommendations",
                "recommend",
                "",
                "Positive and negative examples",
                positive=plan["like"],
                negative=plan["exclude_similar"],
            )
        ]
    return []


def seed_tasks(plan: dict, seeds: list[str]) -> list[dict]:
    out = []
    providers = plan["providers"]
    for value in seeds:
        key = canonical(value)
        if key.startswith("orcid:") and "orcid" in providers:
            out.append(task("orcid", "works", key[6:], "Find public works on the author's record"))
        if value.startswith(tuple(OAI)) and "oai" in providers:
            out.append(task("oai", "get_record", value, "Read repository metadata by identifier"))
        if key.startswith("arxiv:") and "arxiv" in providers:
            requested = "arxiv:" + (extract_arxiv_id(value) or key[6:])
            out.append(
                task("arxiv", "resolve", requested, "Resolve preprint identifier", identifier=requested)
            )
        if key.startswith("doi:"):
            if "datacite" in providers:
                out.append(task("datacite", "lookup", key, "Resolve dataset, software and version links"))
            if "crossref" in providers:
                out.append(task("crossref", "lookup", key, "Resolve exact publication and references"))
        if (
            key.startswith(("doi:", "pmid:", "openalex:"))
            and "opencitations" in providers
            and "citations" not in plan["disable"]
        ):
            out.extend(
                task("opencitations", op, key, "Trace seed bibliography")
                for op in ("references", "citations")
            )
        if key.startswith(("bibcode:", "doi:", "arxiv:")) and "ads" in providers:
            field, raw = key.split(":", 1)
            q = f'{field}:"{raw}"' if field != "arxiv" else f'identifier:"arXiv:{raw}"'
            out.append(task("ads", "resolve", q, "Resolve object bibliography", identifier=key))
            if "citations" not in plan["disable"]:
                out.extend(
                    task("ads", op, f"{op}({q})", "Find related publications", seed=key)
                    for op in ("references", "citations")
                )
    return out


def initial(plan: dict) -> list[dict]:
    q, obj, kind = plan["query"], plan["object_name"], plan["kind"]
    out = []
    if obj:
        for provider in plan["providers"]:
            if provider in ("simbad", "spectra", "exoplanet", "vizier"):
                if provider == "simbad" and "aliases" not in plan["disable"]:
                    out.append(task(provider, "aliases", obj, "Resolve astronomical identifiers"))
                out.append(
                    task(provider, "object", obj, "Object bibliography or reference-specific measurements")
                )
    elif "vizier" in plan["providers"] and q:
        out.append(task("vizier", "catalog", q, "Inspect catalog metadata"))
    seeds = list(plan["like"])
    if canonical(q).startswith(("doi:", "bibcode:", "arxiv:", "pmid:", "openalex:", "orcid:", "oai:")):
        seeds.insert(0, q)
    out.extend(recommendations(plan))
    out.extend(seed_tasks(plan, seeds))
    if canonical(q).startswith(("orcid:", "oai:")) and any(a["op"] in ("works", "get_record") for a in out):
        return out
    if (
        q
        and "sciverse" in plan["providers"]
        and "reading" not in plan["disable"]
        and plan["limits"]["full_text"]
    ):
        out.append(task("sciverse", "semantic_search", q, "Find related passages and their source offsets"))
    if not q or (
        canonical(q).startswith(("doi:", "bibcode:", "arxiv:"))
        and any(a["op"] in ("lookup", "resolve") for a in out)
    ):
        return out
    for name in plan["providers"]:
        if name not in SEARCH:
            continue
        op = "search"
        query = q
        if name == "arxiv":
            query = " ".join(t for t in q.split() if words(t)) or q
        if kind == "software" and name not in ("datacite", "openaire", "ascl", "zenodo"):
            query += (
                " astronomy software"
                if re.search(r"\b(batman|rebound|emcee)\b", q, re.IGNORECASE)
                else " software"
            )
        if name == "openaire":
            op = {"project": "projects", "repository": "datasources"}.get(kind, "search")
        if name == "ads" and plan["ads_operator"]:
            query = f"{plan['ads_operator']}({q})"
        out.append(
            task(name, op, query, f"{kind} discovery", year_from=plan["year_from"], year_to=plan["year_to"])
        )
    return out


def terminology(plan: dict, papers: list[dict]) -> list[dict]:
    found = []
    q = plan["query"]
    for key, names in TERMS.items():
        if key in (q + " " + (plan["measurement"] or "")).lower():
            found.extend(dict(term=s, origin="domain dictionary", parent=key, confidence=0.8) for s in names)
    for p in papers:
        if "review" in p["title"].lower() or (p.get("year") or 9999) < 2010:
            for term in re.findall(
                r"(?:also known as|formerly called|also called)\s+([\w -]{3,50})",
                p.get("abstract", ""),
                re.IGNORECASE,
            ):
                found.append(dict(term=term.strip(), origin=p["id"], parent=q, confidence=0.45))
    return found


def focused_query(plan: dict) -> str:
    """Avoid requiring every question word to occur in an arXiv record."""
    query = plan["query"]
    anchors = re.findall(r'"([^"]+)"', query)
    if plan.get("object_name"):
        anchors.append(plan["object_name"])
    if plan.get("measurement"):
        anchors.append(plan["measurement"])
    covered = set(words(" ".join(anchors)))
    terms = [s for s in re.findall(r"[\w-]+", query) if words(s) and not covered.intersection(words(s))]
    terms.sort(key=lambda s: (s.isupper(), any(c.isdigit() for c in s), len(s)), reverse=True)
    return " ".join(dict.fromkeys(anchors + terms[: max(1, 3 - len(anchors))]))


def expand(plan: dict, papers: list[dict], state: dict) -> list[dict]:
    """Plan in response to observations. Never expand the provider allowlist."""
    selected = [p for p in papers if p["selected"]]
    q = plan["query"]
    year = datetime.now(timezone.utc).year
    disabled = plan["disable"]
    names = [n for n in plan["providers"] if n in SEARCH and n not in state["failed"]]
    out = []
    if "citations" not in disabled:
        for p in selected[:4]:
            for record in p["records"]:
                for edge in record.get("links", [])[:3]:
                    if edge["target"].startswith("doi:") and "crossref" in names:
                        out.append(task("crossref", "lookup", edge["target"], "Resolve linked work"))
            if p.get("doi") and "opencitations" in plan["providers"]:
                op = "references" if "review" in p["title"].lower() else "citations"
                out.append(
                    task("opencitations", op, canonical(p["doi"]), "Foundational or subsequent studies")
                )
            if "ads" in names and ("review" in p["title"].lower() or (p["year"] or year) < year - 8):
                out.extend(seed_tasks({**plan, "providers": ["ads"]}, [p["id"]]))
            if "europe_pmc" in names:
                for key in p["identifiers"]:
                    if key.startswith("pmid:"):
                        out.extend(
                            task("europe_pmc", op, key[5:], "Trace life science references")
                            for op in ("references", "citations")
                        )
    if "ads" in names:
        for p in papers[:10]:
            if p["id"].startswith("bibcode:") and "ads" not in p["sources"]:
                out.extend(seed_tasks({**plan, "providers": ["ads"], "disable": ["citations"]}, [p["id"]]))
    if (
        not names
        or not q
        or set(BRANCHES).issubset(disabled)
        or canonical(q).startswith(("arxiv:", "doi:", "bibcode:", "orcid:", "oai:", "ascl:"))
    ):
        return out
    main = "crossref" if "crossref" in names else names[0]
    if state["round"] == 1:
        if "arxiv" in names and "terminology" not in disabled:
            hits = sum("arxiv" in p["sources"] for p in selected)
            focused = focused_query(plan)
            if hits < 3 and focused and len(words(focused)) < len(words(q)):
                out.append(
                    task(
                        "arxiv", "search", focused, f"Only {hits} relevant arXiv hits. Reduce required terms"
                    )
                )
        if plan["kind"] == "software" and "terminology" not in disabled:
            for branch in ("methods", "validation", "alternative implementation", "limitations"):
                out.append(
                    task(
                        main, "search", f"{q} software {branch}", "Find software applications and limitations"
                    )
                )
        if plan["kind"] in ("dataset", "instrument") and "terminology" not in disabled:
            for branch in ("calibration", "reprocessing", "pipeline"):
                out.append(task(main, "search", f"{q} {branch}", "Find analysis of shared observations"))
        if "terminology" not in disabled:
            state["terms"].extend(terminology(plan, papers))
            for item in state["terms"][:5]:
                term = item["term"]
                expanded = re.sub(
                    re.escape(item["parent"]), lambda _, term=term: term, q, flags=re.IGNORECASE
                )
                if expanded == q:
                    expanded += " " + term
                out.append(task(main, "search", expanded, f"Terminology from {item['origin']}"))
        for alias in state["aliases"][:2]:
            out.append(
                task(main, "search", q.replace(plan["object_name"], alias), "Alternative object identifier")
            )
        if any(r.get("measurements") for p in selected for r in p["records"]):
            out.append(
                task(main, "search", q + " methods assumptions tables", "Compare measurement definitions")
            )
        if plan["measurement"]:
            out.append(
                task(main, "search", q + " " + plan["measurement"], "Locate original tables and methods")
            )
        if len(selected) < 3 and "terminology" not in disabled:
            out.append(
                task(
                    main,
                    "search",
                    " ".join(words(q)) + " review",
                    "Sparse coverage. Seek foundational reviews",
                )
            )
        if len(papers) > 2 * len(selected) and "terminology" not in disabled:
            out.append(task(main, "search", f'"{q}"', "Low relevance. Require the original phrase"))
        if (
            "recent" not in disabled
            and main in {"crossref", "semantic_scholar"}
            and not plan["year_to"]
            and not any((p["year"] or 0) >= year - 1 for p in selected)
        ):
            out.append(
                task(
                    main,
                    "search",
                    q,
                    "Missing recent studies",
                    year_from=max(year - 1, plan["year_from"] or 0),
                )
            )
    if "challenge" not in disabled and selected:
        offset = (state["round"] - 1) * 2
        for term in CHALLENGES[offset : offset + 2]:
            out.append(task(main, "challenge", f"{q} {term}", "Seek qualifications and independent checks"))
    if "pages" not in disabled and state["round"] < 5:
        for name in names:
            if (
                name in state["more"]
                and name != "europe_pmc"
                and (name != "openalex_semantic" or state["round"] < 2)
            ):
                out.append(task(name, "search", q, "Additional provider page", page=state["round"] + 1))
    return out
