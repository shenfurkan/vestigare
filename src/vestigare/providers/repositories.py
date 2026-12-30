"""Public repositories and bibliographies. Each operation consumes one HTTP request."""

from __future__ import annotations

from collections.abc import Callable
import re
from urllib.parse import quote

from bs4 import BeautifulSoup
from lxml import etree

from vestigare import __version__
from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.identifiers.doi import DOI_PATTERN, normalize_doi

CATALOGS = ("zenodo", "figshare", "dryad", "hal", "hal_theses", "dblp", "osti", "archive_org")
OAI = {
    "oai:arXiv.org:": "https://oaipmh.arxiv.org/oai",
    "oai:zenodo.org:": "https://zenodo.org/oai2d",
    "oai:dspace.mit.edu:": "https://dspace.mit.edu/server/oai/request",
    "oai:HAL:": "https://api.archives-ouvertes.fr/oai/hal/",
}
NS = {
    "o": "http://www.openarchives.org/OAI/2.0/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "d": "http://www.openarchives.org/OAI/2.0/oai_dc/",
}


def strings(value: object) -> list[str]:
    values = value if isinstance(value, list) else [value]
    return [x.strip() for x in values if isinstance(x, str) and x.strip()]


def text(value: object) -> str:
    return next(iter(strings(value)), "")


def plain(value: object) -> str:
    value = text(value)
    return BeautifulSoup(value, "html.parser").get_text(" ", strip=True) if "<" in value else value


def doi(value: object) -> str | None:
    values = {normalize_doi(s).lower() for s in strings(value)}
    valid = [s for s in values if DOI_PATTERN.fullmatch(s)]
    return valid[0] if len(valid) == 1 else None


def relations(entries: list[dict], field: str, fallback: str = "related") -> list[dict]:
    """Keep a dataset's DOI separate from the identifiers of articles using it."""
    links = []
    for item in entries:
        target = doi(item.get("identifier"))
        if target:
            relation = text(item.get(field)) or fallback
            links.append(dict(target="doi:" + target, relation=relation, verified=False))
    return links


def zenodo(row: dict) -> dict:
    m = row["metadata"]
    record = str(row["id"])
    files = [f["key"] for f in row.get("files") or [] if text(f.get("key")).lower().endswith(".pdf")]
    kind = (m.get("resource_type") or {}).get("type")
    return dict(
        provider_id=record,
        title=m.get("title"),
        doi=doi(row.get("doi") or m.get("doi")),
        authors=[a["name"] for a in m.get("creators") or [] if a.get("name")],
        abstract=plain(m.get("description")),
        year=m.get("publication_date"),
        publication_type=kind,
        links=relations(m.get("related_identifiers") or [], "relation"),
        url=f"https://zenodo.org/records/{record}",
        license=(m.get("license") or {}).get("id"),
        pdf_file=files[0]
        if len(files) == 1 and m.get("access_right") == "open" and kind == "publication"
        else None,
    )


def dryad(row: dict) -> dict:
    return dict(
        provider_id=str(row["id"]),
        title=row.get("title"),
        doi=doi(row.get("identifier")),
        year=row.get("publicationDate"),
        publication_type="dataset",
        abstract=plain(row.get("abstract")),
        authors=[
            name
            for a in row.get("authors") or []
            if (name := " ".join(filter(None, [a.get("firstName"), a.get("lastName")])) or a.get("name"))
        ],
        links=relations(row.get("relatedWorks") or [], "relationship"),
        url=f"https://datadryad.org/dataset/{quote(row['identifier'], safe=':/')}",
    )


def figshare(row: dict) -> dict:
    return dict(
        provider_id=str(row["id"]),
        title=row.get("title"),
        doi=doi(row.get("doi")),
        year=row.get("published_date"),
        publication_type=row.get("defined_type_name"),
        url=f"https://figshare.com/articles/{row['id']}",
        links=relations([{"identifier": row.get("resource_doi")}], "relation", "supplements"),
    )


def hal(row: dict) -> dict:
    return dict(
        provider_id=row["halId_s"],
        title=text(row.get("title_s")),
        abstract=text(row.get("abstract_s")),
        publication_type=row.get("docType_s"),
        year=row.get("producedDateY_i"),
        authors=strings(row.get("authFullName_s")),
        doi=doi(row.get("doiId_s")),
        arxiv_id=extract_arxiv_id(text(row.get("arxivId_s"))),
        url=f"https://hal.science/{row['halId_s']}",
    )


def dblp(row: dict) -> dict:
    info = row["info"]
    people = (info.get("authors") or {}).get("author") or []
    if not isinstance(people, list):
        people = [people]
    return dict(
        provider_id=info["key"],
        title=plain(info.get("title")),
        doi=doi(info.get("doi")),
        authors=[a["text"] if isinstance(a, dict) else a for a in people],
        year=info.get("year"),
        venue=text(info.get("venue")),
        publication_type=info.get("type"),
        url=f"https://dblp.org/rec/{info['key']}",
    )


def osti(row: dict) -> dict:
    record = str(row["osti_id"])
    return dict(
        provider_id=record,
        title=row.get("title"),
        doi=doi(row.get("doi")),
        year=row.get("publication_date"),
        authors=list(dict.fromkeys(strings(row.get("authors")))),
        venue=row.get("journal_name"),
        publication_type=row.get("product_type"),
        abstract=row.get("description"),
        url=f"https://www.osti.gov/biblio/{record}",
        public_pdf=any(
            link.get("rel") == "fulltext"
            and link.get("href") == f"https://www.osti.gov/servlets/purl/{record}"
            for link in row.get("links") or []
        ),
    )


def archive_org(row: dict) -> dict:
    key = row["identifier"]
    return dict(
        provider_id=key,
        title=text(row.get("title")),
        authors=strings(row.get("creator")),
        abstract=plain(row.get("description")),
        doi=doi(row.get("doi")),
        year=row.get("year"),
        arxiv_id=extract_arxiv_id(key[6:]) if key.startswith("arxiv-") else None,
        publication_type="archived text",
        url="https://archive.org/details/" + quote(key, safe=""),
    )


def orcid(data: dict, author: str, limit: int) -> list[dict]:
    rows = []
    for group in data["group"]:
        for work in group.get("work-summary") or []:
            if work.get("visibility") != "public":
                continue
            ids = (work.get("external-ids") or {}).get("external-id") or []
            key = doi(
                [
                    v.get("external-id-value")
                    for v in ids
                    if v.get("external-id-type") == "doi" and v.get("external-id-relationship") == "self"
                ]
            )
            rows.append(
                dict(
                    provider_id=f"{author}/{work['put-code']}",
                    doi=key,
                    title=(((work.get("title") or {}).get("title") or {}).get("value")),
                    year=((work.get("publication-date") or {}).get("year") or {}).get("value"),
                    publication_type=work.get("type"),
                    url="https://orcid.org/" + author,
                    links=[dict(target="orcid:" + author, relation="listed_on", verified=False)],
                )
            )
            break
        if len(rows) >= limit:
            break
    return rows


def oai_records(raw: bytes, expected: str | None = None) -> list[dict]:
    """Read Dublin Core records without following links, external DTDs or entities."""
    root = etree.fromstring(raw, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    if root.getroottree().docinfo.doctype or root.tag != "{" + NS["o"] + "}OAI-PMH":
        raise ValueError("Expected OAI-PMH metadata without a DTD")
    error = root.find("o:error", NS)
    if error is not None:
        if error.get("code") in ("idDoesNotExist", "noRecordsMatch"):
            return []
        raise ValueError("Repository rejected the OAI-PMH request")
    verb = "GetRecord" if expected or root.find("o:GetRecord", NS) is not None else "ListRecords"
    records = root.findall(f"o:{verb}/o:record", NS)
    if not records or (expected and len(records) != 1):
        raise ValueError("Expected OAI-PMH records")
    results = []
    for record in records:
        key = record.findtext("o:header/o:identifier", namespaces=NS)
        if not key or (expected and key != expected):
            raise ValueError("Conflicting OAI-PMH identifier")
        if record.find("o:header", NS).get("status") == "deleted":
            continue
        dc = record.find("o:metadata/d:dc", NS)
        if dc is None:
            raise ValueError("Expected oai_dc metadata")
        fields = {
            k: strings([x.text for x in dc.findall("dc:" + k, NS)])
            for k in ("title", "creator", "identifier", "description", "date", "type", "relation")
        }
        ids = fields["identifier"]
        results.append(
            dict(
                provider_id=key,
                title=text(fields["title"]),
                authors=fields["creator"],
                year=text(fields["date"]),
                abstract=text(fields["description"]),
                doi=doi(ids),
                publication_type=text(fields["type"]),
                arxiv_id=next((a for i in ids if (a := extract_arxiv_id(i))), None),
                links=relations([{"identifier": i} for i in fields["relation"]], "relation"),
                url=next((i for i in ids if i.startswith("https://")), None),
            )
        )
    return results


def fetch(request: Callable, name: str, query: str, page: int, limit: int, timeout: float) -> list[dict]:
    start = (page - 1) * limit
    if name == "oai":
        endpoint = next((url for prefix, url in OAI.items() if query.startswith(prefix)), None)
        if not endpoint:
            raise ValueError("Unsupported OAI-PMH repository")
        params = dict(verb="GetRecord", metadataPrefix="oai_dc", identifier=query)
        return oai_records(request(endpoint, params, timeout, raw=True), query)
    if name == "orcid":
        if not re.fullmatch(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]", query):
            raise ValueError("Expected an ORCID iD")
        data = request(
            f"https://pub.orcid.org/v3.0/{query}/works", {}, timeout, headers={"Accept": "application/json"}
        )
        return orcid(data, query, limit)
    if name == "zenodo":
        data = request("https://zenodo.org/api/records", dict(q=query, size=limit, page=page), timeout)
        return [zenodo(r) for r in data["hits"]["hits"][:limit]]
    if name == "dryad":
        data = request(
            "https://datadryad.org/api/v2/search", dict(q=query, per_page=limit, page=page), timeout
        )
        return [dryad(r) for r in data["_embedded"]["stash:datasets"][:limit]]
    if name == "figshare":
        body = dict(search_for=query, page_size=limit, page=page)
        return [
            figshare(r)
            for r in request("https://api.figshare.com/v2/articles/search", {}, timeout, body=body)[:limit]
        ]
    if name in ("hal", "hal_theses"):
        params = dict(
            q=query,
            rows=limit,
            start=start,
            wt="json",
            fl="halId_s,title_s,abstract_s,doiId_s,arxivId_s,docType_s,authFullName_s,producedDateY_i",
        )
        if name == "hal_theses":
            params["fq"] = "docType_s:THESE"
        data = request("https://api.archives-ouvertes.fr/search/", params, timeout)
        return [hal(r) for r in data["response"]["docs"][:limit]]
    if name == "dblp":
        params = dict(q=query, h=limit, f=start, format="json", app="Vestigare_" + __version__)
        data = request("https://api.dblp.org/v1/search/publ/api", params, timeout)
        hits = data["result"]["hits"]
        return [dblp(r) for r in (hits.get("hit") or [])[:limit]]
    if name == "osti":
        data = request(
            "https://www.osti.gov/api/v1/records",
            dict(q=query, rows=limit, page=page),
            timeout,
            headers={"Accept": "application/json"},
        )
        return [osti(r) for r in data[:limit]]
    if name == "archive_org":
        params = {
            "q": f"mediatype:texts AND ({query})",
            "rows": limit,
            "page": page,
            "output": "json",
            "fl[]": ["identifier", "title", "year", "creator", "description", "doi"],
        }
        data = request("https://archive.org/advancedsearch.php", params, timeout)
        return [archive_org(r) for r in data["response"]["docs"][:limit]]
    raise ValueError("Unknown repository")
