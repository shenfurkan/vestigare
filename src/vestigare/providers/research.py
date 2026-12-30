"""One bounded request per operation. Only fixed service hosts receive requests."""

from __future__ import annotations

import asyncio
import json
import os
from urllib.parse import quote

import requests

from vestigare.providers.projection import _normalise, _check_metadata, _provider_rows
from vestigare.providers.http import http_request
from vestigare.providers.search import _search_provider
from vestigare.identifiers.canonical import canonical
from vestigare.providers import archives, repositories
from vestigare.providers.ads import ADS_SEARCH_API, ADS_SEARCH_FIELDS
from vestigare.providers.astronomy import astronomy, tap
from vestigare.providers.catalogs import OPENALEX_API, OPENALEX_SELECT, _SEMANTIC_SCHOLAR_FIELDS
from vestigare.providers.safe_xml import parse_xml
from vestigare.providers.sciverse import call_sciverse
from vestigare.providers.context import _credentials, literature_providers

PMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
CROSSREF = "https://api.crossref.org/works"
DATACITE = "https://api.datacite.org/dois"
OPENAIRE = "https://api.openaire.eu/graph/v4/"
ASTRO = ("simbad", "exoplanet", "spectra", "vizier")
ADS_COLLECTIONS = ("mast", "ascl")
FAMILIES = {
    **dict.fromkeys(ADS_COLLECTIONS, "ads"),
    "hal_theses": "hal",
    "recommendations": "semantic_scholar",
    "openalex_semantic": "openalex",
    "spectra": "exoplanet",
}
SEARCH = (
    "arxiv",
    "crossref",
    "ads",
    "sciverse",
    "semantic_scholar",
    "openalex",
    "openalex_semantic",
    "datacite",
    "openaire",
    "core",
    "europe_pmc",
    "openreview",
    "inspire",
    "ntrs",
    *repositories.CATALOGS,
    *ADS_COLLECTIONS,
    "annas_archive",
)
PROVIDERS = (*SEARCH, *ASTRO, "recommendations", "opencitations", "orcid", "oai")
PRICES = {"openalex": 0.001, "openalex_semantic": 0.001}
KEYS = {
    "openalex": "OPENALEX_API_KEY",
    "openalex_semantic": "OPENALEX_API_KEY",
    "opencitations": "OPENCITATIONS_TOKEN",
    "openaire": "OPENAIRE_TOKEN",
    "core": "CORE_API_KEY",
}


def readiness() -> dict:
    known = literature_providers()
    for name in ADS_COLLECTIONS:
        known[name] = known["ads"]
    known["recommendations"] = known["semantic_scholar"].copy()
    result = {}
    for name in PROVIDERS:
        info = known.get(name, {})
        key = KEYS.get(name)
        result[name] = {
            "available": info.get("available", name != "core" or bool(os.getenv("CORE_API_KEY"))),
            "requires": info.get(
                "requires",
                {
                    "core": key,
                    "orcid": "ORCID iD",
                    "oai": "OAI-PMH identifier from a supported repository",
                    "annas_archive": "Explicit archive search, availability varies",
                }.get(name, "public"),
            ),
            "optional_token": key if name != "core" else None,
            "usd_per_request": PRICES.get(name, 0),
        }
    return result


def token(name: str) -> str | None:
    if name in KEYS:
        return os.getenv(KEYS[name])
    return _credentials().get(FAMILIES.get(name, name))


def request(
    url: str,
    params: dict,
    timeout: float,
    *,
    headers: dict | None = None,
    body: dict | None = None,
    raw: bool = False,
    bound: int = 10_000_000,
) -> dict | list | bytes:
    resp = http_request(
        "POST" if body else "GET",
        url,
        params=params,
        json=body,
        headers=headers or {},
        stream=True,
        timeout=timeout,
        allow_redirects=False,
    )
    try:
        if resp.status_code != 200:
            raise requests.HTTPError(response=resp)
        data = bytearray()
        for block in resp.iter_content(65536):
            if len(data) + len(block) > bound:
                raise ValueError("Response exceeds size limit")
            data.extend(block)
    finally:
        resp.close()
    return bytes(data) if raw else json.loads(data)


def first(data: list | None, key: str) -> str | None:
    return (data or [{}])[0].get(key)


def year(value: object) -> int | None:
    return int(str(value)[:4]) if str(value)[:4].isdigit() else None


def link(relation: str, target: str, reverse: bool = False) -> dict:
    return {"relation": relation, "target": canonical(target), "reverse": reverse, "verified": True}


def datacite(row: dict) -> dict:
    a = row["attributes"]
    links = []
    for item in a.get("relatedIdentifiers") or []:
        if item.get("relatedIdentifierType") != "DOI":
            continue
        relation = item["relationType"]
        kind, reverse = {
            "Cites": ("cites", False),
            "IsCitedBy": ("cites", True),
            "References": ("references", False),
            "IsReferencedBy": ("references", True),
            "IsVersionOf": ("has_version", True),
            "HasVersion": ("has_version", False),
            "IsNewVersionOf": ("supersedes", False),
            "IsPreviousVersionOf": ("supersedes", True),
            "IsSupplementTo": ("has_supplement", True),
            "IsSupplementedBy": ("has_supplement", False),
        }.get(relation, (relation, False))
        links.append(link(kind, item["relatedIdentifier"], reverse))
    return dict(
        doi=a["doi"],
        title=first(a.get("titles"), "title"),
        year=year(a.get("publicationYear")),
        authors=[x["name"] for x in a.get("creators") or [] if x.get("name")],
        publication_type=(a.get("types") or {}).get("resourceTypeGeneral"),
        links=links,
        abstract=first(a.get("descriptions"), "description"),
        url=a.get("url"),
    )


def openaire(row: dict) -> dict:
    def doi(item: dict) -> str | None:
        return next(
            (p["value"] for p in item.get("pids") or [] if p.get("scheme", "").lower() == "doi"), None
        )

    return dict(
        provider_id=row["id"],
        doi=doi(row),
        title=row.get("mainTitle") or row.get("name") or row.get("officialName") or row.get("title"),
        publication_type=row.get("type"),
        year=year(row.get("publicationDate")),
        authors=[a["fullName"] for a in row.get("authors") or [] if a.get("fullName")],
        links=[
            link((item.get("relClass") or "related"), doi(item))
            for item in row.get("relatedProducts") or []
            if doi(item)
        ],
    )


def crossref(row: dict) -> dict:
    item = _normalise("crossref", row)
    item["links"] = [link("cites", r["DOI"]) for r in row.get("reference") or [] if r.get("DOI")]
    for change in row.get("updated-by") or []:
        if change.get("type") == "retraction":
            item["is_retracted"] = True
        if change.get("type") == "correction" and change.get("DOI"):
            item["links"].append(link("corrects", change["DOI"], True))
    if (item["title"] or "").upper().startswith("RETRACTED"):
        item["is_retracted"] = True
    return item


def europe(row: dict) -> dict:
    return dict(
        provider_id=f"{row['source']}:{row['id']}",
        pmid=row.get("pmid") or (row["id"] if row["source"] == "MED" else None),
        pmcid=row.get("pmcid"),
        title=row.get("title"),
        doi=row.get("doi"),
        abstract=row.get("abstractText"),
        authors=(row.get("authorString") or "").split(", ") if row.get("authorString") else [],
        year=year(row.get("pubYear")),
        publication_type=row.get("pubType"),
        oa=row.get("isOpenAccess") == "Y",
    )


def s2_id(value: str) -> str:
    key = canonical(value)
    prefix, _, raw = key.partition(":")
    return {"doi": "DOI:", "arxiv": "ARXIV:", "pmid": "PMID:", "s2": ""}[prefix] + raw


def fetch(task: dict, timeout: float, limit: int, key: str | None) -> list[dict]:
    name, op, q = task["provider"], task["op"], task["query"]
    page = task.get("page", 1)
    start = (page - 1) * limit
    auth = {"Authorization": f"Bearer {key}"} if key else {}
    if name in repositories.CATALOGS or name in ("orcid", "oai"):
        return repositories.fetch(request, name, q, page, limit, timeout)
    if name == "annas_archive":
        return archives.search(request, q, page, limit, timeout)
    if name in ASTRO:
        variant = "aliases" if op == "aliases" else name
        url, params = tap(variant, q, limit)
        data = request(url, params, timeout, raw=name == "vizier")
        return astronomy(variant, q, data.decode() if isinstance(data, bytes) else data)
    if name in PRICES:
        params = {
            "search.semantic" if name == "openalex_semantic" else "search": q,
            "page": page,
            "per_page": limit,
            "select": OPENALEX_SELECT,
        }
        if key:
            params["api_key"] = key
        rows = request(OPENALEX_API, params, timeout)["results"]
        return [{**_normalise("openalex", row), "openalex": row["id"]} for row in rows]
    if name == "recommendations":
        data = request(
            "https://api.semanticscholar.org/recommendations/v1/papers/",
            {"limit": limit, "fields": _SEMANTIC_SCHOLAR_FIELDS},
            timeout,
            headers={"x-api-key": key} if key else {},
            body={
                "positivePaperIds": [s2_id(v) for v in task["positive"]],
                "negativePaperIds": [s2_id(v) for v in task["negative"]],
            },
        )
        return [{**_normalise("semantic_scholar", r), "s2": r["paperId"]} for r in data["recommendedPapers"]]
    if name == "opencitations":
        data = request(
            f"https://api.opencitations.net/index/v2/{op}/{quote(q, safe='/:')}",
            {},
            timeout,
            headers={"authorization": key} if key else {},
        )
        direction = "cited" if op == "references" else "citing"
        rows = []
        for pair in data[start : start + limit]:
            ids = dict(v.split(":", 1) for v in pair[direction].split() if ":" in v)
            rows.append(
                {k: ids[k] for k in ("doi", "pmid", "openalex") if k in ids}
                | {"provider_id": ids.get("omid"), "links": [link("cites", q, op == "references")]}
            )
        return rows
    if name == "datacite":
        if op == "lookup":
            data = request(f"{DATACITE}/{quote(q.removeprefix('doi:'), safe='/')}", {}, timeout)
            return [datacite(data["data"])]
        data = request(DATACITE, {"query": q, "page[number]": page, "page[size]": limit}, timeout)
        return [datacite(r) for r in data["data"]]
    if name == "openaire":
        entity = op if op in {"projects", "datasources"} else "research-products"
        data = request(
            OPENAIRE + entity, {"search": q, "page_size": limit, "page": page}, timeout, headers=auth
        )
        return [openaire(r) for r in data["results"]]
    if name == "ads" or name in ADS_COLLECTIONS:
        if name == "mast":
            missions = ("HST", "JWST", "Copernicus", "EUVE", "FUSE", "GALEX", "IUE", "K2", "Kepler", "TESS")
            groups = " OR ".join("bibgroup:" + mission for mission in missions)
            q = f"({groups}) AND ({q})"
        if name == "ascl":
            if canonical(q).startswith("ascl:"):
                q = f'identifier:"{canonical(q)}"'
            q = f"bibstem:ascl.soft AND ({q})"
        rows = request(
            ADS_SEARCH_API,
            {
                "q": q,
                "fl": ",".join([*ADS_SEARCH_FIELDS, "esources"]),
                "rows": limit,
                "sort": "score desc",
                "start": start,
            },
            timeout,
            headers=auth,
        )["response"]["docs"]
        records = []
        for r in rows:
            item = _normalise("ads", r)
            item["bibcode"] = r["bibcode"]
            item["ads_pdf"] = "ADS_PDF" in (r.get("esources") or []) and "OPENACCESS" in (
                r.get("property") or []
            )
            if name == "ascl":
                identifiers = (canonical(i) for i in r.get("identifier") or [])
                item["ascl"] = next((i for i in identifiers if i.startswith("ascl:")), None)
            records.append(item)
        return records
    if name == "crossref" and op == "lookup":
        data = request(f"{CROSSREF}/{quote(q.removeprefix('doi:'), safe='/')}", {}, timeout)
        return [crossref(data["message"])]
    if name == "arxiv" and op == "resolve":
        from vestigare.providers.catalogs import ARXIV_API, _arxiv_entry, _NS

        raw = request(ARXIV_API, {"id_list": q.removeprefix("arxiv:"), "max_results": 1}, timeout, raw=True)
        return [_normalise("arxiv", _arxiv_entry(e)) for e in parse_xml(raw).findall("a:entry", _NS)]
    if name == "sciverse":
        from vestigare.providers.query_guard import _empty_result, _public_query, _score

        if op == "semantic_search":
            try:
                response = asyncio.run(
                    call_sciverse(
                        op, token=key, timeout=timeout, query=_public_query(q), top_k=limit, mode="balanced"
                    )
                )
            except Exception as exc:
                if _empty_result(exc):
                    return []
                raise
            rows = []
            for hit in response["hits"][:limit]:
                doc, offset = hit.get("doc_id"), hit.get("offset")
                if not isinstance(doc, str) or not doc.strip() or type(offset) is not int or offset < 0:
                    continue
                row = _normalise(name, hit)
                row["provider_id"] = row["provider_id"] or doc
                row["passage"] = {
                    "doc_id": doc,
                    "offset": offset,
                    "score": _score(hit),
                    "page_no": hit.get("page_no"),
                    "chunk_id": hit.get("chunk_id"),
                    "chunk": hit.get("chunk") if isinstance(hit.get("chunk"), str) else "",
                }
                rows.append(row)
            return rows
        if op == "read_content":
            offset = task["offset"]
            data = asyncio.run(
                call_sciverse(op, token=key, timeout=timeout, doc_id=q, offset=offset, limit=2000)
            )
            text = data.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 2000:
                raise ValueError("Missing or oversized Sciverse context")
            for field, length in (("bytes_returned", len(text.encode())), ("chars_returned", len(text))):
                if field in data and data[field] != length:
                    raise ValueError("Sciverse context length mismatch")
            if data.get("doc_id", q) != q or data.get("offset", offset) != offset:
                raise ValueError("Sciverse context does not match the requested source")
            return [
                dict(
                    context=text,
                    next_offset=data.get("next_offset"),
                    cursor_verified=data.get("next_offset") == offset + len(text),
                    more=data.get("more") is True,
                )
            ]
        payload = asyncio.run(
            call_sciverse(
                "search_papers",
                token=key,
                timeout=timeout,
                query=_public_query(q),
                collection="papers",
                page=page,
                page_size=limit,
                impact_boost="MILD",
            )
        )
        return [_normalise(name, r) for r in payload["results"]]
    if name in {"arxiv", "crossref", "semantic_scholar"}:
        result = _search_provider(
            name,
            {
                "query": q,
                "limit": limit,
                "page": page,
                "year_from": task.get("year_from"),
                "year_to": task.get("year_to"),
            },
            key,
            timeout,
        )
        if _check_metadata(name, result)["status"] != "completed":
            raise ValueError("Invalid catalog response")
        rows = [_normalise(name, r) for r in _provider_rows(name, result)]
        if name == "semantic_scholar":
            for r in rows:
                r["s2"] = r["provider_id"]
        return rows
    if name == "core":
        data = request(
            "https://api.core.ac.uk/v3/search/works",
            {"q": q, "limit": limit, "offset": start},
            timeout,
            headers=auth,
        )
        return [
            dict(
                doi=r.get("doi"),
                title=r.get("title"),
                provider_id=str(r["id"]),
                abstract=r.get("abstract"),
                year=year(r.get("yearPublished")),
                text=r.get("fullText") if op == "read" else None,
            )
            for r in data["results"]
        ]
    if name == "europe_pmc":
        if op == "read":
            raw = request(
                f"{PMC}/{quote(q, safe='')}/fullTextXML", {}, timeout, raw=True, bound=task["bound"]
            )
            root = parse_xml(raw)
            body = root.find(".//body")
            return (
                [
                    {
                        "pmcid": q,
                        "text": "\n".join("".join(p.itertext()) for p in body.iter("p")),
                        "location": "Europe PMC body paragraphs",
                    }
                ]
                if body is not None
                else []
            )
        if op in {"references", "citations"}:
            data = request(
                f"{PMC}/MED/{quote(q, safe='')}/{op}",
                {"format": "json", "page": page, "pageSize": limit},
                timeout,
            )
            kind = op[:-1]
            return [
                {**europe(r), "links": [link("cites", "pmid:" + q, op == "references")]}
                for r in data[kind + "List"].get(kind, [])
            ]
        data = request(
            f"{PMC}/search",
            {
                "query": q,
                "format": "json",
                "resultType": "core",
                "pageSize": limit,
                "cursorMark": task.get("cursor", "*"),
            },
            timeout,
        )
        return [europe(r) for r in data["resultList"].get("result", [])]
    if name == "openreview":
        data = request(
            "https://api2.openreview.net/notes/search",
            {"term": q, "limit": limit, "offset": start, "group": "forum"},
            timeout,
        )
        rows = []
        for r in data["notes"]:
            if r.get("replyto") or r.get("forum", r["id"]) != r["id"]:
                continue
            values = {k: v.get("value") if isinstance(v, dict) else v for k, v in r["content"].items()}
            if not values.get("title"):
                continue
            venue = values.get("venue") or ""
            status = next(
                (s for s in ("withdrawn", "rejected", "accepted") if s in venue.lower()), "submission"
            )
            rows.append(
                dict(
                    provider_id=r["id"],
                    title=values["title"],
                    authors=values.get("authors") or [],
                    venue=venue,
                    publication_type=status,
                    abstract=values.get("abstract"),
                )
            )
        return rows
    if name == "inspire":
        data = request(
            "https://inspirehep.net/api/literature",
            {
                "q": q,
                "page": page,
                "size": limit,
                "fields": "titles,dois,arxiv_eprints,earliest_date,authors,abstracts,collaborations",
            },
            timeout,
        )
        return [
            dict(
                provider_id=str(hit["id"]),
                title=first(m.get("titles"), "title"),
                abstract=first(m.get("abstracts"), "value"),
                doi=first(m.get("dois"), "value"),
                arxiv_id=first(m.get("arxiv_eprints"), "value"),
                year=year(m.get("earliest_date")),
                authors=[a["full_name"] for a in m.get("authors", []) if a.get("full_name")],
                collaborations=m.get("collaborations"),
            )
            for hit in data["hits"]["hits"]
            for m in [hit["metadata"]]
        ]
    if name == "ntrs":
        data = request(
            "https://ntrs.nasa.gov/api/citations/search",
            {"q": q, "page.size": limit, "page.from": start},
            timeout,
        )
        return [
            dict(
                provider_id=str(r["id"]),
                title=r.get("title"),
                doi=r.get("doi"),
                abstract=r.get("abstract"),
                publication_type=r.get("stiType"),
                year=year(r.get("publicationDate") or r.get("distributionDate")),
            )
            for r in data["results"]
        ]
    raise ValueError("Unknown provider")
