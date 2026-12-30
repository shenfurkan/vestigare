"""Cross-source verification for one paper identifier or retained artifact.

Reports retraction, correction, erratum, expression-of-concern and version
status only when a source states it. Unknown fields stay ``None``; a source
failure is recorded, never converted into a negative answer. This is metadata
verification, not a scientific validity claim.
"""

from __future__ import annotations

import re
import urllib.parse

import vestigare.providers.ads as ads
from vestigare.citations.artifact import compare_artifact, read_artifact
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
from vestigare.identifiers.doi import DOI_PATTERN, normalize_doi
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


def _crossref(doi: str, timeout: float) -> dict:
    payload = _get_json(f"{CROSSREF_API}/{urllib.parse.quote(doi, safe='/')}", timeout)
    message = payload.get("message")
    if not isinstance(message, dict):
        raise RuntimeError("Crossref response is missing its work record")
    titles = message.get("title")
    title = titles[0] if isinstance(titles, list) and titles else None
    updated_by = message.get("updated-by") if isinstance(message.get("updated-by"), list) else []
    update_to = message.get("update-to") if isinstance(message.get("update-to"), list) else []
    notices = [
        notice for direction, entries in (("updated-by", updated_by), ("update-to", update_to))
        for entry in entries if (notice := _crossref_notice(entry, direction, doi))
    ]
    for notice in notices:
        if notice["direction"] == "update-to" and isinstance(title, str):
            notice["title"] = title
    retractions = list(dict.fromkeys(
        n["notice_doi"] for n in notices
        if n["direction"] == "updated-by" and n["type"] in _RETRACTION_TYPES and n["notice_doi"]
    ))
    corrections = list(dict.fromkeys(
        n["notice_doi"] for n in notices
        if n["direction"] == "updated-by" and n["type"] in _CORRECTION_TYPES and n["notice_doi"]
    ))
    # No retraction notice in Crossref is absence of evidence, not a negative.
    retracted = True if retractions or (isinstance(title, str) and title.upper().startswith("RETRACTED")) else None
    return {
        "title": title,
        "type": message.get("type"),
        "publisher": message.get("publisher"),
        "venue": (message.get("container-title") or [None])[0]
        if isinstance(message.get("container-title"), list) else None,
        "citation_count": message.get("is-referenced-by-count")
        if type(message.get("is-referenced-by-count")) is int else None,
        "retracted": retracted,
        "retraction_dois": retractions,
        "correction_dois": corrections,
        "notices": notices,
        "relations": _crossref_relations(message),
    }


def _apply_crossref_result(result, record):
    result["sources"]["crossref"] = {"status": "completed"}
    for key in ("title", "retracted", "citation_count"):
        if result[key] is None:
            result[key] = record[key]
    result["retraction_dois"] = record["retraction_dois"]
    result["correction_dois"] = record["correction_dois"]
    result["crossref_type"] = record["type"]
    if result.get("venue") is None:
        result["venue"] = record["venue"]
    result["notices"].extend(record["notices"])


def _ads(identifier_type: str, identifier: str, timeout: float) -> dict:
    if identifier_type == "doi":
        query = f'doi:"{identifier}"'
    elif identifier_type == "bibcode":
        query = f'bibcode:"{identifier}"'
    else:
        query = f'identifier:"arXiv:{re.sub(r"v\d+$", "", identifier)}"'
    token = ads.get_ads_token()
    response = ads.search_ads(query, sort="relevance", rows=1, token=token, timeout=timeout)
    docs = response["docs"]
    if not docs:
        return {"status": "not_found"}
    record = docs[0]
    properties = record.get("property") if isinstance(record.get("property"), list) else []
    identifiers = record.get("identifier") if isinstance(record.get("identifier"), list) else []
    dois = record.get("doi") if isinstance(record.get("doi"), list) else []
    arxiv_id = next(
        (found for value in identifiers if isinstance(value, str) and (found := extract_arxiv_id(value))),
        None,
    )
    return {
        "status": "completed",
        "bibcode": record.get("bibcode"),
        "title": (record.get("title") or [None])[0] if isinstance(record.get("title"), list) else record.get("title"),
        "doi": dois[0] if dois else None,
        "arxiv_id": arxiv_id,
        "refereed": True if "REFEREED" in properties else False if "NOTREFEREED" in properties else None,
        "open_access": "OPENACCESS" in properties,
        "citation_count": record.get("citation_count") if type(record.get("citation_count")) is int else None,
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
    match = re.search(r"v(\d+)$", entry_id)
    raw_doi = entry.findtext("arxiv:doi", default=None, namespaces=_ATOM)
    doi = normalize_doi(raw_doi) if isinstance(raw_doi, str) and raw_doi.strip() else None
    if doi and not DOI_PATTERN.fullmatch(doi):
        doi = None
    journal_ref = entry.findtext("arxiv:journal_ref", default=None, namespaces=_ATOM)
    return {
        "status": "completed",
        "id": extract_arxiv_id(entry_id) or base,
        "version": int(match.group(1)) if match else None,
        "updated": entry.findtext("a:updated", default=None, namespaces=_ATOM),
        "published": entry.findtext("a:published", default=None, namespaces=_ATOM),
        "title": title,
        "doi": doi,
        "journal_ref": " ".join(journal_ref.split()) if isinstance(journal_ref, str) and journal_ref.strip() else None,
    }


def _location_doi(value):
    if not isinstance(value, str):
        return None
    doi = normalize_doi(value)
    return doi if DOI_PATTERN.fullmatch(doi) else None


def _openalex(doi, arxiv_id, timeout):
    if doi:
        target = "https://doi.org/" + urllib.parse.quote(doi, safe="/")
    else:
        target = "https://arxiv.org/abs/" + urllib.parse.quote(re.sub(r"v\d+$", "", arxiv_id), safe="/")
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
    locations, seen = [], set()
    raw_locations = payload.get("locations") if isinstance(payload.get("locations"), list) else []
    for location in raw_locations:
        if not isinstance(location, dict) or len(locations) >= 20:
            continue
        source = location.get("source") if isinstance(location.get("source"), dict) else {}
        item = {
            "version": location.get("version") if isinstance(location.get("version"), str) else None,
            "doi": _location_doi(location.get("doi")),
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
    return {
        "status": "completed",
        "id": payload.get("id"),
        "doi": _location_doi(payload.get("doi")),
        "title": payload.get("title") if isinstance(payload.get("title"), str) else None,
        "type": payload.get("type") if isinstance(payload.get("type"), str) else None,
        "is_retracted": payload.get("is_retracted") if type(payload.get("is_retracted")) is bool else None,
        "is_pulled": payload.get("is_pulled") if type(payload.get("is_pulled")) is bool else None,
        "primary_version": primary.get("version") if isinstance(primary.get("version"), str) else None,
        "primary_doi": _location_doi(primary.get("doi")),
        "primary_source": primary_source.get("display_name")
        if isinstance(primary_source.get("display_name"), str) else None,
        "arxiv_id": extract_arxiv_id(arxiv_value) if arxiv_value else None,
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
    if not results:
        return {"status": "not_found"}
    record = next(
        (
            row for row in results
            if isinstance(row, dict) and (_location_doi(row.get("doi")) or "").lower() == doi.lower()
        ),
        next((row for row in results if isinstance(row, dict)), None),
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
    retracted = any("retracted publication" in value.lower() for value in pub_types)
    return {
        "status": "completed",
        "title": record.get("title") if isinstance(record.get("title"), str) else None,
        "pmid": _record_id(record.get("pmid")),
        "pmcid": _record_id(record.get("pmcid")),
        "publication_types": pub_types,
        "retracted": True if retracted else None,
        "notices": notices,
    }


def _unique_dois(values):
    seen, result = set(), []
    for value in values:
        if not value or value.lower() in seen:
            continue
        seen.add(value.lower())
        result.append(value)
    return result


def _requested_arxiv_version(identifier):
    found = extract_arxiv_id(identifier) if isinstance(identifier, str) else None
    match = re.search(r"v(\d+)$", found) if found else None
    return int(match.group(1)) if match else None


def verify_paper(identifier=None, *, timeout=VERIFY_TIMEOUT_SECONDS, artifact=None) -> dict:
    """Verify one exact identifier or retained artifact across public metadata sources."""
    if identifier is not None and (not isinstance(identifier, str) or not identifier.strip()):
        raise ValueError("Verification identifier must not be empty")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError("Verification timeout must be positive (seconds)")
    artifact_record = read_artifact(artifact, identifier=identifier) if artifact else None
    if artifact_record and not (isinstance(identifier, str) and identifier.strip()):
        recorded = artifact_record["identity"]
        identifier = next(
            (
                value for value in (
                    recorded.get("doi") if not extract_arxiv_id(recorded.get("doi") or "") else None,
                    recorded.get("arxiv_id"),
                    recorded.get("doi"),
                    recorded.get("bibcode"),
                ) if value
            ),
            None,
        )
        if not identifier:
            raise ValueError("Artifact has no DOI, arXiv identifier, or bibcode; provide an identifier")
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError("Verification identifier must not be empty")
    identifier = identifier.strip()
    identifier_type, value = _classify(identifier)

    result = {
        "schema_version": VERIFY_SCHEMA_VERSION,
        "claim_eligible": False,
        "identifier": identifier,
        "identifier_type": identifier_type,
        "doi": value if identifier_type == "doi" else None,
        "bibcode": value if identifier_type == "bibcode" else None,
        "arxiv_id": value if identifier_type == "arxiv" else None,
        "title": None,
        "retracted": None,
        "retraction_dois": [],
        "correction_dois": [],
        "refereed": None,
        "open_access": None,
        "citation_count": None,
        "arxiv_version": None,
        "notices": [],
        "version": {
            "is_preprint": None,
            "is_published": None,
            "published_doi": None,
            "journal_ref": None,
            "relations": [],
            "locations": [],
            "arxiv_requested_version": _requested_arxiv_version(identifier),
            "arxiv_latest_version": None,
            "arxiv_latest_updated": None,
            "newer_arxiv_version_available": None,
        },
        "sources": {},
    }
    if result["arxiv_id"] is None and result["doi"]:
        result["arxiv_id"] = extract_arxiv_id(result["doi"])

    crossref_record = None
    crossref_attempted = None
    doi = result["doi"]
    if doi and not extract_arxiv_id(doi):
        crossref_attempted = doi
        try:
            crossref_record = _crossref(doi, timeout)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            result["sources"]["crossref"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            _apply_crossref_result(result, crossref_record)
    elif doi:
        result["sources"]["crossref"] = {"status": "skipped", "reason": "requires a journal DOI"}
    else:
        result["sources"]["crossref"] = {"status": "skipped", "reason": "requires a DOI"}

    ads_record = None
    try:
        ads.get_ads_token()
    except RuntimeError:
        result["sources"]["ads"] = {"status": "skipped", "reason": "missing or invalid ADS/SciX token"}
    else:
        try:
            ads_record = _ads(identifier_type, value, timeout)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            # A configured token means a failure here is a provider failure, not
            # a skipped source; record it as deferred so it cannot read as absent.
            result["sources"]["ads"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            result["sources"]["ads"] = {"status": ads_record.pop("status")}
            if result["sources"]["ads"]["status"] == "completed":
                result["bibcode"] = result["bibcode"] or ads_record.get("bibcode")
                result["doi"] = result["doi"] or ads_record.get("doi")
                result["arxiv_id"] = result["arxiv_id"] or ads_record.get("arxiv_id")
                for key in ("refereed", "open_access", "citation_count"):
                    if result[key] is None:
                        result[key] = ads_record.get(key)
                if result["title"] is None:
                    result["title"] = ads_record.get("title")

    openalex_record = None
    openalex_doi = result["doi"] if result["doi"] and not extract_arxiv_id(result["doi"]) else None
    openalex_arxiv = result["arxiv_id"] or extract_arxiv_id(result["doi"] or "")
    if openalex_doi or openalex_arxiv:
        try:
            openalex_record = _openalex(openalex_doi, openalex_arxiv, timeout)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            result["sources"]["openalex"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            result["sources"]["openalex"] = {"status": openalex_record.pop("status")}
            if result["sources"]["openalex"]["status"] == "completed":
                if result["title"] is None:
                    result["title"] = openalex_record.get("title")
                if result["doi"] is None and openalex_record.get("doi"):
                    result["doi"] = openalex_record["doi"]
                if result["arxiv_id"] is None and openalex_record.get("arxiv_id"):
                    result["arxiv_id"] = openalex_record["arxiv_id"]
    else:
        result["sources"]["openalex"] = {"status": "skipped", "reason": "requires a DOI or arXiv identifier"}

    arxiv_record = None
    arxiv_candidate = result["arxiv_id"] or (
        artifact_record["identity"].get("arxiv_id") if artifact_record else None
    ) or extract_arxiv_id(result["doi"] or "")
    if arxiv_candidate:
        try:
            arxiv_record = _arxiv(arxiv_candidate, timeout)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            # Same transport/parse boundary as Crossref for the arXiv API.
            result["sources"]["arxiv"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            result["sources"]["arxiv"] = {"status": arxiv_record.pop("status")}
            if result["sources"]["arxiv"]["status"] == "completed":
                result["arxiv_version"] = arxiv_record.get("version")
                if result["arxiv_id"] is None:
                    result["arxiv_id"] = arxiv_record.get("id") or arxiv_candidate
                if result["title"] is None:
                    result["title"] = arxiv_record.get("title")
                if arxiv_record.get("doi"):
                    if result["doi"] is None or extract_arxiv_id(result["doi"]):
                        result["doi"] = arxiv_record["doi"]
    else:
        result["sources"]["arxiv"] = {"status": "skipped", "reason": "no exact arXiv identifier"}

    journal_doi = result["doi"] if result["doi"] and not extract_arxiv_id(result["doi"]) else None
    if journal_doi and journal_doi != crossref_attempted:
        crossref_attempted = journal_doi
        try:
            crossref_record = _crossref(journal_doi, timeout)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            result["sources"]["crossref"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            _apply_crossref_result(result, crossref_record)

    europe_record = None
    europe_doi = journal_doi
    if europe_doi:
        try:
            europe_record = _europe_pmc(europe_doi, timeout)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            result["sources"]["europe_pmc"] = {"status": "deferred", "error": type(exc).__name__}
        else:
            result["sources"]["europe_pmc"] = {"status": europe_record.pop("status")}
            if result["sources"]["europe_pmc"]["status"] == "completed":
                if result["title"] is None:
                    result["title"] = europe_record.get("title")
                result["notices"].extend(europe_record.get("notices", []))
                if europe_record.get("retracted") is True:
                    result["retracted"] = True
    else:
        result["sources"]["europe_pmc"] = {"status": "skipped", "reason": "requires a journal DOI"}

    result["notices"] = _sort_notices(result["notices"])
    notice_work = any(notice["direction"] == "update-to" for notice in result["notices"])
    if any(
        notice["direction"] == "updated-by" and notice["type"] in _RETRACTION_TYPES
        for notice in result["notices"]
    ):
        result["retracted"] = True
    if openalex_record and openalex_record.get("is_retracted") is True and not notice_work:
        result["retracted"] = True
    result["retraction_dois"] = _unique_dois(
        (notice["notice_doi"] for notice in result["notices"]
         if notice["direction"] == "updated-by" and notice["type"] in _RETRACTION_TYPES)
    )
    result["correction_dois"] = _unique_dois(
        (notice["notice_doi"] for notice in result["notices"]
         if notice["direction"] == "updated-by" and notice["type"] in _CORRECTION_TYPES)
    )
    _assemble_version(
        result, crossref_record, openalex_record, arxiv_record,
        result["version"]["arxiv_requested_version"], identifier_type,
    )
    if result["doi"] and not DOI_PATTERN.fullmatch(normalize_doi(result["doi"])):
        result["doi"] = None
    if artifact_record:
        result["artifact"] = compare_artifact(artifact_record, result)
    return result


__all__ = ["VERIFY_SCHEMA_VERSION", "format_verification", "read_artifact", "verify_paper"]
