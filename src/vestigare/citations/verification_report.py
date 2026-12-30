"""Version assembly and human formatting for paper verification records."""

from __future__ import annotations

import re

from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.identifiers.doi import DOI_PATTERN, normalize_doi

_VERSION_RELATIONS = {
    "has-manuscript", "has-preprint", "has-version", "is-identical-to", "is-manuscript-of",
    "is-original-form-of", "is-preprint-of", "is-replaced-by", "is-same-as",
    "is-variant-form-of", "is-version-of", "replaces",
}


_PUBLISHED_CROSSREF_TYPES = {
    "book", "book-chapter", "book-section", "book-series", "journal-article", "journal-issue",
    "monograph", "proceedings", "proceedings-article", "reference-book", "report",
}


def _normal_type(value):
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    return re.sub(r"[\s-]+", "_", value.strip().lower())


def _crossref_date(value):
    if not isinstance(value, dict):
        return None
    parts = value.get("date-parts")
    if isinstance(parts, list) and parts and isinstance(parts[0], list):
        numbers = [part for part in parts[0] if type(part) is int]
        if numbers:
            return "-".join(f"{value:0{4 if index == 0 else 2}d}" for index, value in enumerate(numbers))
    timestamp = value.get("date-time")
    return timestamp[:10] if isinstance(timestamp, str) and len(timestamp) >= 10 else None


def _record_id(value):
    return str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def _crossref_notice(entry, direction, own_doi):
    if not isinstance(entry, dict):
        return None
    other = entry.get("DOI")
    if not isinstance(other, str) or not DOI_PATTERN.fullmatch(normalize_doi(other)):
        return None
    other = normalize_doi(other)
    raw_type = entry.get("type")
    label = entry.get("label") if isinstance(entry.get("label"), str) else None
    return {
        "provider": "crossref",
        "source": entry.get("source") if isinstance(entry.get("source"), str) else None,
        "type": _normal_type(raw_type),
        "label": label or (raw_type if isinstance(raw_type, str) else None),
        "direction": direction,
        "notice_doi": other if direction == "updated-by" else own_doi,
        "target_doi": own_doi if direction == "updated-by" else other,
        "date": _crossref_date(entry.get("updated")),
        "title": None,
        "record_id": _record_id(entry.get("record-id")),
        "reference": None,
    }


def _crossref_relations(message):
    relations = []
    relation = message.get("relation")
    if not isinstance(relation, dict):
        return relations
    for key, entries in relation.items():
        if key not in _VERSION_RELATIONS or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            target = entry.get("id")
            if not isinstance(target, str) or not target.strip():
                continue
            id_type = entry.get("id-type") if isinstance(entry.get("id-type"), str) else None
            value = normalize_doi(target) if id_type == "doi" else target.strip()
            if id_type == "doi" and not DOI_PATTERN.fullmatch(value):
                continue
            relations.append(
                {
                    "type": key,
                    "id_type": id_type,
                    "id": value,
                    "asserted_by": entry.get("asserted-by") if isinstance(entry.get("asserted-by"), str) else None,
                    "source": "crossref",
                }
            )
    return relations


def _europe_pmc_notice(entry, notice_type, direction, own_doi):
    reference = entry.get("reference") if isinstance(entry.get("reference"), str) else None
    match = DOI_PATTERN.search(reference) if reference else None
    extracted = normalize_doi(match.group(0).rstrip(".,;)")) if match else None
    extracted = extracted if extracted and DOI_PATTERN.fullmatch(extracted) else None
    return {
        "provider": "europe_pmc",
        "source": entry.get("source") if isinstance(entry.get("source"), str) else None,
        "type": notice_type,
        "label": entry.get("type") if isinstance(entry.get("type"), str) else None,
        "direction": direction,
        "notice_doi": extracted if direction == "updated-by" else own_doi,
        "target_doi": own_doi if direction == "updated-by" else extracted,
        "date": None,
        "title": None,
        "record_id": _record_id(entry.get("id")),
        "reference": reference,
    }


def _assemble_version(result, crossref, openalex, arxiv, requested_version, identifier_type):
    version = result["version"]
    relations = crossref.get("relations", []) if crossref else []
    version["relations"] = relations
    if openalex:
        version["locations"] = openalex.get("locations", [])
    if arxiv:
        version["journal_ref"] = arxiv.get("journal_ref")
    is_preprint = is_published = None
    crossref_type = result.get("crossref_type")
    if identifier_type == "arxiv" or (
        result.get("doi") and extract_arxiv_id(result["doi"]) and identifier_type != "bibcode"
    ):
        is_preprint, is_published = True, False
    if crossref_type == "posted-content":
        is_preprint, is_published = True, False
    elif crossref_type in _PUBLISHED_CROSSREF_TYPES:
        is_preprint, is_published = False, True
    if result.get("refereed") is True and is_published is not True:
        is_published = True
        if is_preprint is None:
            is_preprint = False
    if openalex:
        primary_version = openalex.get("primary_version")
        same_doi = openalex.get("doi") and result.get("doi") and openalex["doi"].lower() == result["doi"].lower()
        if is_preprint is None and is_published is None:
            if primary_version == "publishedVersion":
                is_preprint, is_published = False, True
            elif primary_version == "submittedVersion":
                is_preprint, is_published = True, False
        elif primary_version == "publishedVersion" and same_doi:
            is_published = True
            if is_preprint is None:
                is_preprint = False
    if arxiv and identifier_type == "arxiv":
        is_preprint, is_published = True, False
    published_doi = None
    if is_published is True and result.get("doi") and not extract_arxiv_id(result["doi"]):
        published_doi = result["doi"]
    candidates = []
    if arxiv and arxiv.get("doi") and not extract_arxiv_id(arxiv["doi"]):
        candidates.append(arxiv["doi"])
    for relation in relations:
        if relation["type"] == "is-preprint-of" and relation.get("id_type") == "doi":
            candidates.append(relation["id"])
    if openalex:
        if openalex.get("primary_version") == "publishedVersion" and openalex.get("doi"):
            candidates.append(openalex["doi"])
        candidates.extend(
            location["doi"] for location in openalex.get("locations", [])
            if location.get("version") == "publishedVersion" and location.get("doi")
        )
    for candidate in candidates:
        if candidate and not extract_arxiv_id(candidate):
            published_doi = published_doi or candidate
    version["is_preprint"] = is_preprint
    version["is_published"] = is_published
    version["published_doi"] = published_doi
    latest_version = result.get("arxiv_version")
    version["arxiv_latest_version"] = latest_version
    version["arxiv_latest_updated"] = arxiv.get("updated") if arxiv else None
    version["arxiv_requested_version"] = requested_version
    version["newer_arxiv_version_available"] = (
        latest_version > requested_version
        if type(latest_version) is int and type(requested_version) is int
        else None
    )
    return version


def _sort_notices(notices):
    return sorted(notices, key=lambda n: 0 if n["direction"] == "updated-by" else 1)




def format_verification(result: dict) -> str:
    """Render a compact, explicit verification summary."""
    def flag(value, true, false, unknown):
        return unknown if value is None else true if value is True else false

    arxiv_display = result.get("arxiv_id") or "[unavailable]"
    version = result.get("version") or {}
    if result.get("arxiv_version") and not re.search(r"v\d+$", arxiv_display):
        arxiv_display += f"v{result['arxiv_version']}"
    lines = [
        f"Paper: {result.get('title') or '[title unavailable]'}",
        (
            f"DOI: {result.get('doi') or '[unavailable]'} | "
            f"Bibcode: {result.get('bibcode') or '[unavailable]'} | "
            f"arXiv: {arxiv_display}"
        ),
        (
            f"Retracted: {flag(result.get('retracted'), 'YES', 'no', 'unknown')} | "
            f"Refereed: {flag(result.get('refereed'), 'yes', 'no', 'unknown')} | "
            f"Open access: {flag(result.get('open_access'), 'yes', 'no', 'unknown')} | "
            f"Citations: {result.get('citation_count') if result.get('citation_count') is not None else 'unknown'}"
        ),
    ]
    if result.get("retraction_dois"):
        lines.append("Retraction DOI(s): " + ", ".join(result["retraction_dois"]))
    if result.get("correction_dois"):
        lines.append("Correction DOI(s): " + ", ".join(result["correction_dois"]))
    if result.get("notices"):
        lines.append("Notices:")
        for notice in result["notices"]:
            detail = " | ".join(
                str(part) for part in (
                    notice.get("direction"), notice.get("type"), notice.get("notice_doi"),
                    notice.get("target_doi") if notice.get("direction") == "update-to" else None,
                    notice.get("date"), notice.get("source"),
                ) if part
            )
            lines.append("  " + detail)
    state = "preprint" if version.get("is_preprint") is True else (
        "published" if version.get("is_published") is True else "unknown"
    )
    version_line = f"Version: {state}"
    if version.get("published_doi"):
        version_line += f" | Published DOI: {version['published_doi']}"
    if version.get("journal_ref"):
        version_line += f" | Journal ref: {version['journal_ref']}"
    lines.append(version_line)
    if version.get("arxiv_latest_version") is not None:
        arxiv_line = f"arXiv latest: v{version['arxiv_latest_version']}"
        if version.get("arxiv_requested_version") is not None:
            arxiv_line += f" (requested v{version['arxiv_requested_version']})"
        if version.get("newer_arxiv_version_available") is not None:
            arxiv_line += " | newer available: " + (
                "YES" if version["newer_arxiv_version_available"] else "no"
            )
        lines.append(arxiv_line)
    for relation in version.get("relations") or []:
        lines.append(f"  relation {relation.get('type')}: {relation.get('id')} ({relation.get('source')})")
    artifact = result.get("artifact")
    if artifact:
        recorded = artifact.get("identity") or {}
        lines.append(f"Artifact: {artifact.get('path')} ({artifact.get('kind')})")
        lines.append(
            "  Recorded: "
            f"DOI {recorded.get('doi') or '[unavailable]'} | "
            f"arXiv {recorded.get('arxiv_id') or '[unavailable]'} | "
            f"Bibcode {recorded.get('bibcode') or '[unavailable]'}"
        )
        comparisons = artifact.get("comparisons") or {}
        lines.append(
            "  Matches: "
            f"DOI {flag(comparisons.get('doi'), 'yes', 'no', 'unknown')} | "
            f"arXiv {flag(comparisons.get('arxiv_id'), 'yes', 'no', 'unknown')} | "
            f"Bibcode {flag(comparisons.get('bibcode'), 'yes', 'no', 'unknown')}"
        )
        version_comparison = comparisons.get("version") or {}
        if version_comparison.get("recorded_arxiv_version") is not None:
            lines.append(
                f"  Recorded arXiv v{version_comparison['recorded_arxiv_version']} | "
                f"latest v{version_comparison.get('latest_arxiv_version') or 'unknown'} | "
                f"newer available: {flag(version_comparison.get('newer_arxiv_version_available'), 'YES', 'no', 'unknown')}"
            )
        for warning in artifact.get("warnings") or []:
            lines.append(f"  Warning: {warning}")
    for name, outcome in result["sources"].items():
        detail = outcome.get("reason") or outcome.get("error")
        lines.append(f"  {name}: {outcome['status']}" + (f" — {detail}" if detail else ""))
    return "\n".join(lines)
