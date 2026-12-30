"""Cross-source verification for one paper identifier or retained artifact.

Reports retraction, correction, erratum, expression-of-concern and version
status only when a source states it. Unknown fields stay ``None``; a source
failure is recorded, never converted into a negative answer. This is metadata
verification, not a scientific validity claim.
"""

from __future__ import annotations

from collections.abc import Iterable
import math
from pathlib import Path
import re
from typing import cast
import urllib.parse

import vestigare.providers.ads as ads
from vestigare.citations.artifact import compare_artifact, metadata_text, read_artifact
from vestigare.citations.verification_report import (
    _assemble_version,
    _crossref_notice,
    _crossref_relations,
    _europe_pmc_notice,
    _record_id,
    _sort_notices,
    format_verification,
)
from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.identifiers.canonical import canonical
from vestigare.identifiers.doi import valid_doi
from vestigare.providers.http import http_get
from vestigare.providers.safe_xml import parse_xml

VERIFY_SCHEMA_VERSION = 1
CROSSREF_API = "https://api.crossref.org/works"
ARXIV_API = "https://export.arxiv.org/api/query"
OPENALEX_API = "https://api.openalex.org/works"
EUROPE_PMC_API = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
VERIFY_TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 5_000_000
_ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
_RETRACTION_TYPES = {"retraction", "partial_retraction"}
_CORRECTION_TYPES = {"addendum", "clarification", "correction", "corrigendum", "erratum"}
_EP_NOTICE_TYPES = {
    "erratum in": ("erratum", "updated-by"),
    "erratum for": ("erratum", "update-to"),
    "retraction in": ("retraction", "updated-by"),
    "retraction of": ("retraction", "update-to"),
    "expression of concern in": ("expression_of_concern", "updated-by"),
    "expression of concern for": ("expression_of_concern", "update-to"),
    "corrected and republished in": ("correction", "updated-by"),
    "corrected and republished from": ("correction", "update-to"),
}


def _classify(identifier: str) -> tuple[str, str]:
    classified = ads.classify_ads_identifier(identifier)
    if classified:
        return classified
    arxiv_id = extract_arxiv_id(identifier)
    if arxiv_id:
        return "arxiv", arxiv_id
    raise ValueError("Verification requires a DOI, ADS bibcode, or arXiv identifier")


def _get_json(url: str, timeout: float) -> dict:
    response = http_get(url, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(f"Verification source HTTP {response.status_code}")
    if len(getattr(response, "content", b"")) > MAX_RESPONSE_BYTES:
        raise RuntimeError("Verification source response exceeds the read bound")
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("Verification source returned a non-object payload")
    return payload


def _crossref(doi: str, timeout: float) -> dict[str, object]:
    payload = _get_json(f"{CROSSREF_API}/{urllib.parse.quote(doi, safe='/')}", timeout)
    message = payload.get("message")
    if not isinstance(message, dict):
        raise RuntimeError("Crossref response is missing its work record")
    if (valid_doi(message.get("DOI")) or "").lower() != doi.lower():
        raise RuntimeError("Crossref work does not match the requested DOI")
    titles = message.get("title")
    title = metadata_text(titles[0]) if isinstance(titles, list) and titles else None
    updated_by = message.get("updated-by") if isinstance(message.get("updated-by"), list) else []
    update_to = message.get("update-to") if isinstance(message.get("update-to"), list) else []
    notices = [
        notice for direction, entries in (("updated-by", updated_by), ("update-to", update_to))
        for entry in entries if (notice := _crossref_notice(entry, direction, doi))
    ]
    for notice in notices:
        if notice["direction"] == "update-to" and isinstance(title, str):
            notice["title"] = title
    return {
        "title": title,
        "type": metadata_text(message.get("type")),
        "publisher": message.get("publisher"),
        "venue": (message.get("container-title") or [None])[0]
        if isinstance(message.get("container-title"), list) else None,
        "citation_count": message.get("is-referenced-by-count")
        if type(message.get("is-referenced-by-count")) is int else None,
        "retracted": True if title and re.match(r"RETRACTED\b", title, re.IGNORECASE) else None,
        "notices": notices,
        "relations": _crossref_relations(message),
    }


def _check_crossref(result, doi: str, timeout: float) -> dict[str, object] | None:
    try:
        record = _crossref(doi, timeout)
    except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
        result["sources"]["crossref"] = {"status": "deferred", "error": type(exc).__name__}
        return None
    result["sources"]["crossref"] = {"status": "completed"}
    for key in ("title", "retracted", "citation_count"):
        if result[key] is None:
            result[key] = record[key]
    result["crossref_type"] = record["type"]
    if result.get("venue") is None:
        result["venue"] = record["venue"]
    result["notices"].extend(record["notices"])
    return record


def _ads(identifier_type: str, identifier: str, timeout: float, token: str) -> dict:
    if identifier_type == "doi":
        query = f'doi:"{identifier}"'
    elif identifier_type == "bibcode":
        query = f'bibcode:"{identifier}"'
    else:
        query = f'identifier:"arXiv:{re.sub(r"v\d+$", "", identifier)}"'
    response = ads.search_ads(query, sort="relevance", rows=1, token=token, timeout=timeout)
    docs = response["docs"]
    if not docs:
        return {"status": "not_found"}
    record: dict[str, object] = docs[0]
    properties = record.get("property")
    if not isinstance(properties, list):
        properties = []
    identifiers = record.get("identifier")
    identifier_values = cast(list[object], identifiers) if isinstance(identifiers, list) else []
    title = record.get("title")
    if isinstance(title, list):
        title = title[0] if title else None
    raw_dois = record.get("doi")
    dois = [doi for value in raw_dois if (doi := valid_doi(value))] if isinstance(raw_dois, list) else []
    arxiv_ids = [aid for value in identifier_values if isinstance(value, str) and (aid := extract_arxiv_id(value))]
    if (
        (identifier_type == "doi" and identifier.lower() not in {d.lower() for d in dois})
        or (identifier_type == "bibcode" and identifier != record.get("bibcode"))
        or (identifier_type == "arxiv" and canonical(identifier) not in {canonical(a) for a in arxiv_ids})
    ):
        return {"status": "not_found"}
    return {
        "status": "completed",
        "bibcode": record.get("bibcode"),
        "title": metadata_text(title),
        "doi": dois[0] if dois else None,
        "arxiv_id": arxiv_ids[0] if arxiv_ids else None,
        "refereed": True if "REFEREED" in properties else False if "NOTREFEREED" in properties else None,
        "open_access": "OPENACCESS" in properties,
        "citation_count": record["citation_count"] if type(record.get("citation_count")) is int else None,
    }


def _arxiv(arxiv_id: str, timeout: float) -> dict:
    base = re.sub(r"v\d+$", "", arxiv_id)
    params = urllib.parse.urlencode({"id_list": base, "max_results": 1})
    response = http_get(f"{ARXIV_API}?{params}", timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(f"arXiv verification HTTP {response.status_code}")
    if len(getattr(response, "content", b"")) > MAX_RESPONSE_BYTES:
        raise RuntimeError("arXiv verification response exceeds the read bound")
    root = parse_xml(response.content)
    entry = root.find("a:entry", _ATOM)
    if entry is None:
        return {"status": "not_found"}
    title = " ".join(entry.findtext("a:title", default="", namespaces=_ATOM).split())
    if title == "Error":
        return {"status": "not_found"}
    entry_id = entry.findtext("a:id", default="", namespaces=_ATOM)
    found = extract_arxiv_id(entry_id)
    if not found or canonical(found) != canonical(base):
        return {"status": "not_found"}
    match = re.search(r"v(\d+)$", found)
    doi = valid_doi(entry.findtext("arxiv:doi", default=None, namespaces=_ATOM))
    journal_ref = entry.findtext("arxiv:journal_ref", default=None, namespaces=_ATOM)
    return {
        "status": "completed",
        "id": found,
        "version": int(match.group(1)) if match else None,
        "updated": entry.findtext("a:updated", default=None, namespaces=_ATOM),
        "published": entry.findtext("a:published", default=None, namespaces=_ATOM),
        "title": title,
        "doi": doi,
        "journal_ref": " ".join(journal_ref.split()) if isinstance(journal_ref, str) and journal_ref.strip() else None,
    }


def _openalex(doi: str | None, arxiv_id: str | None, timeout: float) -> dict[str, object]:
    if doi:
        target = "https://doi.org/" + urllib.parse.quote(doi, safe="/")
    elif arxiv_id:
        target = "https://arxiv.org/abs/" + urllib.parse.quote(re.sub(r"v\d+$", "", arxiv_id), safe="/")
    else:
        raise ValueError("OpenAlex requires a DOI or arXiv identifier")
    response = http_get(f"{OPENALEX_API}/{target}", timeout=timeout)
    if response.status_code == 404:
        return {"status": "not_found"}
    if response.status_code != 200:
        raise RuntimeError(f"OpenAlex verification HTTP {response.status_code}")
    if len(getattr(response, "content", b"")) > MAX_RESPONSE_BYTES:
        raise RuntimeError("OpenAlex verification response exceeds the read bound")
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
        raise RuntimeError("OpenAlex response is missing its work record")
    work_doi = valid_doi(payload.get("doi"))
    if doi and (work_doi or "").lower() != doi.lower():
        return {"status": "not_found"}
    locations, seen = [], set()
    raw_locations = payload.get("locations") if isinstance(payload.get("locations"), list) else []
    for location in raw_locations:
        if not isinstance(location, dict) or len(locations) >= 20:
            continue
        source = location.get("source") if isinstance(location.get("source"), dict) else {}
        item = {
            "version": location.get("version") if isinstance(location.get("version"), str) else None,
            "doi": valid_doi(location.get("doi")),
            "url": location.get("landing_page_url") if isinstance(location.get("landing_page_url"), str)
            else location.get("pdf_url") if isinstance(location.get("pdf_url"), str) else None,
            "source": source.get("display_name") if isinstance(source.get("display_name"), str) else None,
        }
        key = (item["version"], item["doi"], item["url"])
        if key not in seen:
            seen.add(key)
            locations.append(item)
    primary = payload.get("primary_location") if isinstance(payload.get("primary_location"), dict) else {}
    primary_source = primary.get("source") if isinstance(primary.get("source"), dict) else {}
    ids = payload.get("ids") if isinstance(payload.get("ids"), dict) else {}
    arxiv_value = ids.get("arxiv") if isinstance(ids.get("arxiv"), str) else None
    work_arxiv = extract_arxiv_id(arxiv_value or work_doi or "")
    if not doi and arxiv_id and (not work_arxiv or canonical(work_arxiv) != canonical(arxiv_id)):
        return {"status": "not_found"}
    return {
        "status": "completed",
        "id": payload.get("id"),
        "doi": work_doi,
        "title": payload.get("title") if isinstance(payload.get("title"), str) else None,
        "type": payload.get("type") if isinstance(payload.get("type"), str) else None,
        "is_retracted": payload.get("is_retracted") if type(payload.get("is_retracted")) is bool else None,
        "is_pulled": payload.get("is_pulled") if type(payload.get("is_pulled")) is bool else None,
        "primary_version": primary.get("version") if isinstance(primary.get("version"), str) else None,
        "primary_doi": valid_doi(primary.get("doi")),
        "primary_source": primary_source.get("display_name")
        if isinstance(primary_source.get("display_name"), str) else None,
        "arxiv_id": work_arxiv,
        "locations": locations,
    }


def _europe_pmc(doi: str, timeout: float) -> dict:
    query = urllib.parse.urlencode(
        {"query": f'DOI:"{doi}"', "format": "json", "resultType": "core", "pageSize": 2}
    )
    payload = _get_json(f"{EUROPE_PMC_API}?{query}", timeout)
    result_list = payload.get("resultList")
    results = result_list.get("result") if isinstance(result_list, dict) else None
    if not isinstance(results, list):
        raise RuntimeError("Europe PMC response is missing its result list")
    record = next(
        (
            row for row in results
            if isinstance(row, dict) and (valid_doi(row.get("doi")) or "").lower() == doi.lower()
        ),
        None,
    )
    if record is None:
        return {"status": "not_found"}
    pub_type_list = record.get("pubTypeList")
    pub_types = pub_type_list.get("pubType") if isinstance(pub_type_list, dict) else []
    pub_types = [item for item in pub_types if isinstance(item, str)] if isinstance(pub_types, list) else []
    comment_list = record.get("commentCorrectionList")
    comments = comment_list.get("commentCorrection") if isinstance(comment_list, dict) else None
    comments = comments if isinstance(comments, list) else []
    notices = []
    for entry in comments:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("type")
        mapped = _EP_NOTICE_TYPES.get(raw.strip().lower()) if isinstance(raw, str) else None
        if not mapped:
            continue
        notice = _europe_pmc_notice(entry, mapped[0], mapped[1], doi)
        if notice:
            if notice["direction"] == "update-to" and isinstance(record.get("title"), str):
                notice["title"] = record["title"]
            notices.append(notice)
    retracted = any(value.strip().lower() == "retracted publication" for value in pub_types)
    return {
        "status": "completed",
        "title": record.get("title") if isinstance(record.get("title"), str) else None,
        "pmid": _record_id(record.get("pmid")),
        "pmcid": _record_id(record.get("pmcid")),
        "publication_types": pub_types,
        "retracted": True if retracted else None,
        "notices": notices,
    }


def _unique_dois(values: Iterable[str | None]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if not value or value.lower() in seen:
            continue
        seen.add(value.lower())
        result.append(value)
    return result


def _requested_arxiv_version(identifier: str) -> int | None:
    found = extract_arxiv_id(identifier)
    match = re.search(r"v(\d+)$", found) if found else None
    return int(match.group(1)) if match else None


def verify_paper(
    identifier: object = None, *, timeout: object = VERIFY_TIMEOUT_SECONDS, artifact: object = None
) -> dict[str, object]:
    """Verify one exact identifier or retained artifact across public metadata sources."""
    if identifier is not None and (not isinstance(identifier, str) or not identifier.strip()):
        raise ValueError("Verification identifier must not be empty")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0.1:
        raise ValueError("Verification timeout must be finite and at least 0.1 seconds")
    if artifact is not None and (not isinstance(artifact, (str, Path)) or not str(artifact).strip()):
        raise ValueError("Artifact must be a non-empty path")
    if identifier is None and artifact is None:
        raise ValueError("Provide an identifier or --artifact PATH")
    artifact_record = read_artifact(artifact, identifier=identifier) if artifact else None
    recorded = artifact_record["identity"] if artifact_record else None
    if identifier is None and isinstance(recorded, dict):
        identity = cast(dict[str, object], recorded)
        doi = metadata_text(identity.get("doi"))
        identifier = doi if doi and not extract_arxiv_id(doi) else metadata_text(identity.get("arxiv_id"))
        identifier = identifier or doi or metadata_text(identity.get("bibcode"))
    if not identifier:
        raise ValueError("Artifact has no DOI, arXiv identifier, or bibcode; provide an identifier")
    identifier = identifier.strip()
    identifier_type, value = _classify(identifier)

    doi = value if identifier_type == "doi" else None
    arxiv_id = value if identifier_type == "arxiv" else extract_arxiv_id(doi or "")
    requested_version = _requested_arxiv_version(identifier)
    sources: dict[str, dict[str, object]] = {}
    notices: list[dict[str, str | None]] = []
    result: dict[str, object] = {
        "schema_version": VERIFY_SCHEMA_VERSION,
        "claim_eligible": False,
        "identifier": identifier,
        "identifier_type": identifier_type,
        "bibcode": value if identifier_type == "bibcode" else None,
        "title": None,
        "retracted": None,
        "refereed": None,
        "open_access": None,
        "citation_count": None,
        "arxiv_version": None,
        "notices": notices,
        "version": {"locations": [], "journal_ref": None},
        "sources": sources,
    }

    crossref_record = None
    crossref_attempted = None
    if doi and not extract_arxiv_id(doi):
        crossref_attempted = doi
        crossref_record = _check_crossref(result, doi, timeout)
    elif doi:
        sources["crossref"] = {"status": "skipped", "reason": "requires a journal DOI"}
    else:
        sources["crossref"] = {"status": "skipped", "reason": "requires a DOI"}

    try:
        token = ads.get_ads_token()
    except RuntimeError:
        sources["ads"] = {"status": "skipped", "reason": "missing or invalid ADS/SciX token"}
    else:
        try:
            ads_record = _ads(identifier_type, value, timeout, token)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            sources["ads"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            sources["ads"] = {"status": ads_record["status"]}
            if ads_record["status"] == "completed":
                doi = doi or metadata_text(ads_record["doi"])
                arxiv_id = arxiv_id or metadata_text(ads_record["arxiv_id"])
                for key in ("bibcode", "refereed", "open_access", "citation_count", "title"):
                    if result[key] is None:
                        result[key] = ads_record.get(key)

    openalex_record = None
    openalex_doi = doi if doi and not extract_arxiv_id(doi) else None
    arxiv_id = arxiv_id or extract_arxiv_id(doi or "")
    if openalex_doi or arxiv_id:
        try:
            openalex_record = _openalex(openalex_doi, arxiv_id, timeout)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            sources["openalex"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            sources["openalex"] = {"status": openalex_record["status"]}
            if openalex_record["status"] == "completed":
                if result["title"] is None:
                    result["title"] = openalex_record.get("title")
                doi = doi or metadata_text(openalex_record["doi"])
                arxiv_id = arxiv_id or metadata_text(openalex_record["arxiv_id"])
    else:
        sources["openalex"] = {"status": "skipped", "reason": "requires a DOI or arXiv identifier"}

    arxiv_record = None
    arxiv_candidate = arxiv_id
    if not arxiv_candidate and isinstance(recorded, dict):
        identity = cast(dict[str, object], recorded)
        if canonical(metadata_text(identity.get(identifier_type)) or "") == canonical(value):
            arxiv_candidate = metadata_text(identity.get("arxiv_id"))
    if arxiv_candidate:
        try:
            arxiv_record = _arxiv(arxiv_candidate, timeout)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            sources["arxiv"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            sources["arxiv"] = {"status": arxiv_record["status"]}
            if arxiv_record["status"] == "completed":
                result["arxiv_version"] = arxiv_record.get("version")
                arxiv_id = arxiv_id or metadata_text(arxiv_record["id"])
                if result["title"] is None:
                    result["title"] = arxiv_record.get("title")
                if not doi or extract_arxiv_id(doi):
                    doi = metadata_text(arxiv_record["doi"]) or doi
    else:
        sources["arxiv"] = {"status": "skipped", "reason": "no exact arXiv identifier"}

    result["doi"] = doi
    result["arxiv_id"] = arxiv_id
    journal_doi = doi if doi and not extract_arxiv_id(doi) else None
    if journal_doi and journal_doi != crossref_attempted:
        crossref_record = _check_crossref(result, journal_doi, timeout)

    if journal_doi:
        try:
            europe_record = _europe_pmc(journal_doi, timeout)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            sources["europe_pmc"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            sources["europe_pmc"] = {"status": europe_record["status"]}
            if europe_record["status"] == "completed":
                if result["title"] is None:
                    result["title"] = europe_record.get("title")
                notices.extend(europe_record["notices"])
                if europe_record.get("retracted") is True:
                    result["retracted"] = True
    else:
        sources["europe_pmc"] = {"status": "skipped", "reason": "requires a journal DOI"}

    result["notices"] = _sort_notices(notices)
    notice_work = any(notice["direction"] == "update-to" for notice in notices)
    if any(
        notice["direction"] == "updated-by" and notice["type"] in _RETRACTION_TYPES
        for notice in notices
    ):
        result["retracted"] = True
    if openalex_record and openalex_record.get("is_retracted") is True and not notice_work:
        result["retracted"] = True
    result["retraction_dois"] = _unique_dois(
        (notice["notice_doi"] for notice in notices
         if notice["direction"] == "updated-by" and notice["type"] in _RETRACTION_TYPES)
    )
    result["correction_dois"] = _unique_dois(
        (notice["notice_doi"] for notice in notices
         if notice["direction"] == "updated-by" and notice["type"] in _CORRECTION_TYPES)
    )
    _assemble_version(result, crossref_record, openalex_record, arxiv_record, requested_version, identifier_type)
    if artifact_record:
        result["artifact"] = compare_artifact(artifact_record, result)
    return result


__all__ = ["VERIFY_SCHEMA_VERSION", "format_verification", "read_artifact", "verify_paper"]
