"""Canonical identifiers shared by providers and investigations."""

from __future__ import annotations

import re

from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.identifiers.doi import DOI_PATTERN, normalize_doi

ADS_BIBCODE_PATTERN = re.compile(r"\d{4}[A-Za-z0-9.&]{15}")


def canonical(value: str) -> str:
    value = value.strip()
    doi = normalize_doi(value).lower()
    if DOI_PATTERN.fullmatch(doi):
        return "doi:" + doi
    if arxiv := extract_arxiv_id(value):
        return "arxiv:" + re.sub(r"v\d+$", "", arxiv.lower())
    bare = re.sub("^bibcode:", "", value, flags=re.IGNORECASE)
    if ADS_BIBCODE_PATTERN.fullmatch(bare):
        return "bibcode:" + bare
    for kind, pattern in {
        "pmcid": r"(?:pmcid:)?(PMC\d+)",
        "pmid": r"(?:pmid:|https?://pubmed.ncbi.nlm.nih.gov/)(\d+)/?",
        "openalex": r"(?:openalex:|https?://openalex.org/)?(W\d+)",
        "s2": r"(?:semantic_scholar:|s2:)?([a-f\d]{40})",
        "orcid": r"(?:orcid:|https?://orcid.org/)?(\d{4}-\d{4}-\d{4}-\d{3}[0-9X])",
        "ascl": r"(?:ascl:|https?://ascl.net/)(\d{4}\.\d{3})",
    }.items():
        if match := re.fullmatch(pattern, value, re.IGNORECASE):
            return kind + ":" + (match[1].lower() if kind == "s2" else match[1].upper())
    return value


__all__ = ["ADS_BIBCODE_PATTERN", "canonical"]
