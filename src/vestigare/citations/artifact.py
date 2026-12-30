"""Read downloaded or retained paper records without modifying evidence."""

from __future__ import annotations

import json
from pathlib import Path
import re

from vestigare.documents.metadata import extract_pdf_metadata
from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.identifiers.doi import valid_doi
from vestigare.providers.ads import ADS_BIBCODE_PATTERN

ARTIFACT_MAX_BYTES = 2_000_000
PDF_MAX_BYTES = 20_000_000
_UNKNOWN = {"UNKNOWN_TITLE", "UNKNOWN_AUTHOR", "UNKNOWN_YEAR"}
_RECEIPTS = ("provenance.json", "original/provenance.json", "pdf/provenance.json", "mineru/provenance.json")


def metadata_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip() and value.strip() not in _UNKNOWN:
        return value.strip()
    return None


def _base_arxiv(value):
    arxiv_id = extract_arxiv_id(value) if isinstance(value, str) else None
    return re.sub(r"v\d+$", "", arxiv_id) if arxiv_id else None


def _identity(meta):
    requested = valid_doi(meta.get("requested_doi"))
    pdf_doi = valid_doi(meta.get("pdf_doi"))
    doi = valid_doi(meta.get("doi")) or requested or pdf_doi
    arxiv_source = meta.get("arxiv_id") or meta.get("source_url") or meta.get("download_url")
    arxiv_id = extract_arxiv_id(arxiv_source) if isinstance(arxiv_source, str) else None
    arxiv_id = arxiv_id or extract_arxiv_id(doi or "")
    arxiv_version = meta.get("arxiv_version") if type(meta.get("arxiv_version")) is int else None
    if arxiv_version is None and arxiv_id:
        match = re.search(r"v(\d+)$", arxiv_id)
        arxiv_version = int(match.group(1)) if match else None
    bibcode = meta.get("bibcode")
    bibcode = bibcode.strip() if isinstance(bibcode, str) and ADS_BIBCODE_PATTERN.fullmatch(bibcode.strip()) else None
    recorded_at = next(
        (text for key in ("recorded_at", "retrieval_date", "retrieved_utc", "date") if (text := metadata_text(meta.get(key)))),
        None,
    )
    return {
        "doi": doi,
        "arxiv_id": arxiv_id,
        "arxiv_version": arxiv_version,
        "bibcode": bibcode,
        "title": metadata_text(meta.get("title")),
        "requested_doi": requested,
        "pdf_doi": pdf_doi,
        "doi_check": metadata_text(meta.get("doi_check")),
        "channel": metadata_text(meta.get("channel")) or metadata_text(meta.get("source")),
        "recorded_at": recorded_at,
    }


def _load_data(path: Path):
    # A sidecar or nested receipt can be a link even when the input path is safe.
    if path.resolve() != path:
        raise ValueError("Artifact metadata cannot be a link")
    if path.stat().st_size > ARTIFACT_MAX_BYTES:
        raise ValueError("Artifact metadata exceeds read bound")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"Unreadable artifact metadata: {path.name}") from exc


def _artifact(path, meta, kind, *, record=None, run_id=None, paper_id=None):
    return {
        "path": str(path),
        "kind": kind,
        "record": str(record) if record else None,
        "run_id": run_id,
        "paper_id": paper_id,
        "identity": _identity(meta),
    }


def _matches(identifier, paper):
    target_doi = valid_doi(identifier)
    target_arxiv = _base_arxiv(identifier)
    target_bib = identifier.strip() if ADS_BIBCODE_PATTERN.fullmatch(identifier.strip()) else None
    values = [paper.get("id"), paper.get("doi"), paper.get("arxiv_id"), paper.get("bibcode")]
    for key in ("identifiers",):
        if isinstance(paper.get(key), list):
            values.extend(paper[key])
    for record in paper.get("records") or []:
        if isinstance(record, dict):
            values.extend(record.get(key) for key in ("doi", "arxiv_id", "bibcode"))
    artifacts = paper.get("artifacts") if isinstance(paper.get("artifacts"), dict) else {}
    for artifact in artifacts.values():
        if isinstance(artifact, dict):
            values.append(artifact.get("source_url"))
    for value in values:
        if not isinstance(value, str):
            continue
        if target_doi and (valid_doi(value) or "").lower() == target_doi.lower():
            return True
        if target_arxiv and _base_arxiv(value) == target_arxiv:
            return True
        if target_bib and value.strip() == target_bib:
            return True
    return False


def _snapshot(path, papers, identifier, *, run_id=None, created_at=None):
    if not isinstance(papers, list) or not all(isinstance(paper, dict) for paper in papers):
        raise ValueError("Run snapshot has no papers list")
    if identifier:
        selected = next((paper for paper in papers if _matches(identifier, paper)), None)
        if selected is None:
            raise ValueError("Identifier is not present in the run snapshot")
    elif len(papers) == 1:
        selected = papers[0]
    else:
        raise ValueError("Run snapshot has multiple papers; provide an identifier")
    artifact_arxiv: list[str] = []
    record_arxiv: list[str] = []
    if original := metadata_text(selected.get("arxiv_id")):
        record_arxiv.append(original)
    bibcode = metadata_text(selected.get("bibcode"))
    for record in selected.get("records") or []:
        if not isinstance(record, dict):
            continue
        bibcode = bibcode or metadata_text(record.get("bibcode"))
        if recorded := metadata_text(record.get("arxiv_id")):
            record_arxiv.append(recorded)
    artifacts = selected.get("artifacts") if isinstance(selected.get("artifacts"), dict) else {}
    for artifact in artifacts.values():
        if isinstance(artifact, dict) and isinstance(artifact.get("source_url"), str):
            found = extract_arxiv_id(artifact["source_url"])
            if found:
                artifact_arxiv.append(found)
    arxiv_ids = artifact_arxiv + record_arxiv
    arxiv_id = next((value for value in arxiv_ids if re.search(r"v\d+$", value)), None) or (
        arxiv_ids[0] if arxiv_ids else None
    )
    meta = {
        "doi": selected.get("doi"),
        "bibcode": bibcode,
        "arxiv_id": arxiv_id,
        "title": selected.get("title"),
        "recorded_at": created_at,
        "source": "run snapshot",
    }
    return _artifact(
        path,
        meta,
        "snapshot",
        run_id=run_id if isinstance(run_id, str) else None,
        paper_id=selected.get("id") if isinstance(selected.get("id"), str) else None,
    )


def read_artifact(path, *, identifier=None):
    """Inspect one explicit local artifact; never write to it."""
    path = Path(path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"Artifact not found: {path}")
    path = path.resolve()
    if path.is_dir():
        for name in ("result.json", "papers.json"):
            candidate = path / name
            if candidate.is_file():
                data = _load_data(candidate)
                if isinstance(data, dict) and isinstance(data.get("papers"), list):
                    return _snapshot(
                        candidate, data["papers"], identifier,
                        run_id=data.get("run_id"), created_at=data.get("created_at"),
                    )
                if isinstance(data, list):
                    return _snapshot(candidate, data, identifier)
        for name in _RECEIPTS:
            candidate = path / name
            if candidate.is_file():
                data = _load_data(candidate)
                if isinstance(data, dict):
                    return _artifact(candidate, data, "provenance")
        raise ValueError("Artifact directory contains no recognized provenance receipt or run snapshot")
    if not path.is_file():
        raise ValueError("Artifact path is not a regular file or directory")
    if path.suffix.lower() == ".pdf":
        sidecar = path.with_suffix(".json")
        if sidecar.is_file():
            data = _load_data(sidecar)
            if not isinstance(data, dict):
                raise ValueError("Download sidecar must be a JSON object")
            return _artifact(path, data, "pdf", record=sidecar)
        if path.stat().st_size > PDF_MAX_BYTES:
            raise ValueError("PDF artifact exceeds read bound")
        pdf = extract_pdf_metadata(path.read_bytes())
        return _artifact(path, {"doi": pdf.get("pdf_doi"), "title": pdf.get("title")}, "pdf")
    if path.suffix.lower() == ".json":
        data = _load_data(path)
        if isinstance(data, list):
            return _snapshot(path, data, identifier)
        if not isinstance(data, dict):
            raise ValueError("Artifact metadata must be a JSON object or papers list")
        if isinstance(data.get("papers"), list):
            return _snapshot(
                path, data["papers"], identifier,
                run_id=data.get("run_id"), created_at=data.get("created_at"),
            )
        kind = "provenance" if data.get("format") == "vestigare-paper-v1" or "checksums" in data else "sidecar"
        return _artifact(path, data, kind)
    basename = path.name.rsplit(".", 1)[0] if "." in path.name else path.name
    sidecar = path.with_name(basename + ".json")
    if sidecar.is_file():
        data = _load_data(sidecar)
        if not isinstance(data, dict):
            raise ValueError("Download sidecar must be a JSON object")
        return _artifact(path, data, "source", record=sidecar)
    raise ValueError("Artifact needs a PDF with a JSON sidecar, a metadata JSON file, or a retained provenance receipt")


def _resolved_arxiv_ids(result):
    ids = set()
    if _base_arxiv(result.get("arxiv_id")):
        ids.add(_base_arxiv(result["arxiv_id"]))
    for relation in (result.get("version") or {}).get("relations") or []:
        if isinstance(relation, dict) and relation.get("id_type") == "arxiv":
            base = _base_arxiv(relation.get("id"))
            if base:
                ids.add(base)
    return ids


def _resolved_dois(result):
    values = [result.get("doi")]
    version = result.get("version") or {}
    values.append(version.get("published_doi"))
    for relation in version.get("relations") or []:
        if isinstance(relation, dict) and relation.get("id_type") == "doi":
            values.append(relation.get("id"))
    return {doi.lower() for value in values if (doi := valid_doi(value))}


def compare_artifact(artifact, result) -> dict[str, object]:
    recorded = artifact["identity"]
    resolved_dois = _resolved_dois(result)
    resolved_arxiv = _resolved_arxiv_ids(result)
    doi_comparison = None
    if recorded.get("doi"):
        rec_arxiv = _base_arxiv(recorded["doi"])
        if recorded["doi"].lower() in resolved_dois:
            doi_comparison = True
        elif rec_arxiv and rec_arxiv in resolved_arxiv:
            doi_comparison = True
        elif resolved_dois:
            doi_comparison = False
    arxiv_comparison = None
    recorded_arxiv = _base_arxiv(recorded.get("arxiv_id"))
    if recorded_arxiv and resolved_arxiv:
        arxiv_comparison = recorded_arxiv in resolved_arxiv
    bibcode_comparison = None
    if recorded.get("bibcode") and result.get("bibcode"):
        bibcode_comparison = recorded["bibcode"] == result["bibcode"]
    version = result.get("version") or {}
    latest_version = version.get("arxiv_latest_version")
    if latest_version is None:
        latest_version = result.get("arxiv_version")
    recorded_version = recorded.get("arxiv_version")
    published_doi = version.get("published_doi")
    newer = None
    if arxiv_comparison is True and type(recorded_version) is int and type(latest_version) is int:
        newer = latest_version > recorded_version
    comparisons = {
        "doi": doi_comparison,
        "arxiv_id": arxiv_comparison,
        "bibcode": bibcode_comparison,
        "version": {
            "recorded_arxiv_version": recorded_version,
            "latest_arxiv_version": latest_version,
            "newer_arxiv_version_available": newer,
            "published_doi": published_doi,
        },
    }
    warnings: list[str] = []
    if recorded.get("doi_check") == "pdf-metadata-mismatch":
        warnings.append("Download receipt flags a PDF DOI mismatch")
    if doi_comparison is False:
        resolved = result.get("doi") or published_doi
        warnings.append(f"Recorded DOI {recorded['doi']} differs from verified DOI {resolved}")
    if arxiv_comparison is False:
        warnings.append(f"Recorded arXiv ID {recorded['arxiv_id']} differs from verified arXiv ID {result.get('arxiv_id')}")
    if newer is True:
        warnings.append(
            f"Recorded arXiv version v{recorded_version} is behind latest v{latest_version}"
        )
    if published_doi and (recorded.get("doi") or "").lower() != published_doi.lower():
        warnings.append(f"Published version listed: {published_doi}")
    return {**artifact, "comparisons": comparisons, "warnings": warnings}


__all__ = ["ARTIFACT_MAX_BYTES", "PDF_MAX_BYTES", "compare_artifact", "metadata_text", "read_artifact"]
