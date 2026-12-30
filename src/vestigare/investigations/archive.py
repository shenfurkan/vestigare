"""Retain source bytes and inspectable text independently of disposable search caches."""

from __future__ import annotations

import gzip
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile
from tempfile import TemporaryDirectory
from typing import Callable, Iterator
from urllib.parse import quote
import zipfile

from vestigare.documents.pdf import is_valid_pdf
from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.investigations.storage import Project, digest, safe
from vestigare.providers.ads import ADS_BIBCODE_PATTERN
from vestigare.providers.archives import SHADOW, landing
from vestigare.requests.context import _timestamp
from vestigare.requests.storage import read_json, write_json

IMAGES = {".jpg", ".jpeg", ".png", ".pdf", ".eps", ".svg", ".ps", ".tif", ".tiff", ".webp"}
SOURCE_TYPES = {".tex", ".ltx", ".bib", ".bbl", ".sty", ".cls", ".csv", ".dat", ".txt", *IMAGES}
MAX_FILES = 2000
MAX_EXPANDED = 100_000_000
BLOCK = re.compile(
    r"\\(begin|end)\{(equation|align|gather|multline|displaymath|eqnarray|table|tabular|longtable|figure)\*?\}"
    r"|\\\[|\\\]|\$\$"
)


class NoOriginalSource(ValueError):
    """The preprint is distributed without author TeX."""


def coordinates(text: str, path: str) -> Iterator[dict]:
    """Index common display environments without interpreting or running TeX."""
    opened = {}
    for match in BLOCK.finditer(text):
        command, env = match.groups()
        env = env or "display"
        if command == "begin" or match[0] == r"\[" or (match[0] == "$$" and env not in opened):  # nosec B105 - TeX command
            opened[env] = match.start()
        elif env in opened:
            kind = (
                "table"
                if env in {"table", "tabular", "longtable"}
                else "figure"
                if env == "figure"
                else "equation"
            )
            start = opened.pop(env)
            if env != "tabular" or "table" not in opened:
                yield dict(kind=kind, path=path, start=start, end=match.end())


def relative(name: str) -> Path:
    parts = PurePosixPath(name).parts
    if (
        not parts
        or "\\" in name
        or "\0" in name
        or any(p.startswith(".") or ":" in p or p == "/" or p.endswith((" ", ".")) for p in parts)
    ):
        raise ValueError("Unsafe archive path")
    return Path(*parts)


def unpack(raw: bytes, root: Path, bound: int) -> None:
    """Retain the original response and extract only regular source and asset files."""
    bound = min(MAX_EXPANDED, bound - len(raw))
    if bound <= 0:
        raise ValueError("No space for expanded sources")
    gz = raw.startswith(b"\x1f\x8b")
    data = raw
    if gz:
        with gzip.GzipFile(fileobj=BytesIO(raw)) as stream:
            data = stream.read(bound + 1)
        if len(data) > bound:
            raise ValueError("Source exceeds expansion limit")
    if data.startswith(b"%PDF-"):
        raise NoOriginalSource("PDF-only submission")
    target = root / "source"
    target.mkdir()

    def store(name: str, size: int, read: Callable[[], bytes]) -> None:
        nonlocal bound
        dest = target / relative(name)
        if size < 0 or size > bound:
            raise ValueError("Source exceeds expansion limit")
        if dest.suffix.lower() not in SOURCE_TYPES:
            return
        bound -= size
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as output:
            if output.write(read()) != size:
                raise ValueError("Truncated source file")

    if zipfile.is_zipfile(BytesIO(data)):
        extension = ".zip"
        with zipfile.ZipFile(BytesIO(data)) as archive:
            for i, member in enumerate(archive.infolist()):
                if i >= MAX_FILES or stat.S_ISLNK(member.external_attr >> 16):
                    raise ValueError("Unsafe ZIP member")
                if not member.is_dir():
                    store(member.orig_filename, member.file_size, lambda m=member: archive.read(m))
    elif (
        re.search(rb"\\(?:documentclass|documentstyle|begin\{document\}|input\b|def\b)", data[:65536])
        and b"\0" not in data[:512]
    ):
        extension = ".tex"
        store("main.tex", len(data), lambda: data)
    else:
        extension = ".tar"
        with tarfile.open(fileobj=BytesIO(data), mode="r:") as archive:
            for i, member in enumerate(archive):
                if i >= MAX_FILES or not (member.isfile() or member.isdir()) or member.issparse():
                    raise ValueError("Unsafe TAR member")
                if member.isfile():
                    store(member.name, member.size, lambda m=member: archive.extractfile(m).read())
    if not any(
        f.suffix.lower() in {".tex", ".ltx"} and f.is_file() and f.stat().st_size for f in target.rglob("*")
    ):
        raise NoOriginalSource("No author TeX files")
    (root / ("original" + extension + (".gz" if gz else ""))).write_bytes(raw)


def store_pdf(raw: bytes, root: Path, bound: int) -> None:
    from pdfminer.high_level import extract_text

    if len(raw) > bound or not is_valid_pdf(raw):
        raise ValueError("Invalid PDF or storage limit reached")
    (root / "paper.pdf").write_bytes(raw)
    try:
        text = extract_text(BytesIO(raw))
    except Exception:
        return  # Keep the PDF, including scans without a text layer.
    if text.strip() and len(text.encode()) <= bound - len(raw):
        (root / "paper.txt").write_bytes(text.encode())


def routes(paper: dict, plan: dict) -> list[tuple[str, str, str]]:
    """Only construct URLs on supported public hosts from validated identifiers."""
    records = paper["records"]
    names = plan["providers"] if plan["online"] else ("arxiv", "ads", "europe_pmc")
    routes = []
    if "arxiv" in names:
        versions = [r["arxiv_id"] for r in records if r.get("arxiv_id")]
        requested = extract_arxiv_id(plan["query"])
        if (
            requested
            and re.search(r"v\d+$", requested)
            and any(re.sub(r"v\d+$", "", v) == re.sub(r"v\d+$", "", requested) for v in versions)
        ):
            versions = [requested]
        if versions:
            value = max(versions, key=lambda v: int(m[1]) if (m := re.search(r"v(\d+)$", v)) else 0)
            if extract_arxiv_id(value) == value:
                key = quote(value, safe="/")
                routes.append(("arxiv", value, f"https://arxiv.org/pdf/{key}"))
    for r in records:
        local = r["provider"] == "archive" and not plan["online"]
        if local and r.get("archive_provider") in ("osti", "zenodo", *SHADOW):
            # Receipts are eligible for local reads only. Never fetch a stored URL.
            routes.append((r["archive_provider"], r["archive_key"], r["archive_url"]))
        number = r.get("provider_id") or ""
        if (
            r["provider"] == "osti"
            and "osti" in names
            and r.get("public_pdf")
            and re.fullmatch(r"[0-9]+", number)
        ):
            routes.append(("osti", number, f"https://www.osti.gov/servlets/purl/{number}"))
        if r["provider"] == "zenodo" and "zenodo" in names and re.fullmatch(r"[0-9]+", number):
            filename = r.get("pdf_file") or ""
            if re.fullmatch(r"[^/\\\x00-\x1f]+\.pdf", filename, re.IGNORECASE):
                url = f"https://zenodo.org/api/records/{number}/files/{quote(filename, safe='')}/content"
                routes.append(("zenodo", number, url))
        if "ads" in names and (
            (r["provider"] == "ads" and r.get("ads_pdf")) or (local and r.get("channel") == "ads-pdf")
        ):
            bib = r.get("bibcode") or ""
            if ADS_BIBCODE_PATTERN.fullmatch(bib):
                routes.append(("ads", bib, "https://articles.adsabs.harvard.edu/pdf/" + quote(bib)))
        if "europe_pmc" in names and (
            (r["provider"] == "europe_pmc" and r.get("oa"))
            or (local and r.get("channel") == "europe_pmc-pdf")
        ):
            pmc = r.get("pmcid") or ""
            if re.fullmatch(r"PMC\d+", pmc):
                routes.append(("europe_pmc", pmc, f"https://europepmc.org/articles/{pmc}?pdf=render"))
    if plan["online"] and plan.get("include_shadow") and paper.get("doi") and paper.get("verified"):
        doi = paper["doi"]
        if any(
            r.get("verified") and r.get("doi") == doi and r["provider"] in ("ads", "crossref", "arxiv")
            for r in records
        ) and not any(part in (".", "..") for part in doi.split("/")):
            routes.extend((provider, doi, landing(provider, doi)) for provider in SHADOW)
    return list(dict.fromkeys(routes))


def folder(project: Project, provider: str, key: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9.-]", "_", key)[:72]
    return safe(project.papers / f"{provider}-{slug}-{digest(key.encode())[:10]}")


def metadata(paper: dict) -> dict:
    result = {k: paper.get(k) for k in ("doi", "title", "year", "authors", "is_retracted", "verified")}
    for r in paper["records"]:
        for k in ("arxiv_id", "bibcode", "pmcid"):
            if r.get(k):
                result.setdefault(k, r[k])
    return result


def prior_downloads(project: Project) -> Iterator[tuple[dict, str, Path]]:
    """Match old get/latex output only by a sidecar beside a regular file."""
    for parent, dirs, files in os.walk(project.literature, followlinks=False):
        root = Path(parent)
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith((".", "_"))
            and not (root / d).is_symlink()
            and not (root / d).is_junction()
            and not (
                root == project.papers
                and d.startswith(
                    ("arxiv-", "ads-", "europe_pmc-", "zenodo-", "osti-", "scihub-", "annas_archive-")
                )
            )
        ]
        for name in files:
            path = root / name
            if name.startswith(".") or path.suffix.lower() not in (".pdf", ".gz", ".tex", ".zip", ".tar"):
                continue
            sidecar = path.with_suffix(".json")
            if path.is_symlink() or not path.is_file() or sidecar.is_symlink() or not sidecar.is_file():
                continue
            try:
                if sidecar.stat().st_size > 1_000_000:
                    continue
                data = read_json(sidecar)
                identifier = extract_arxiv_id(data.get("arxiv_id") or data.get("download_url"))
            except (OSError, ValueError, RuntimeError):
                continue
            if not identifier or data.get("doi_check") == "pdf-metadata-mismatch":
                continue
            if path.suffix.lower() == ".pdf" and data.get("source"):
                kind = "pdf"
            elif data.get("artifact_type") == "arxiv_latex_source" and name.endswith(
                str(data.get("file_extension") or path.suffix)
            ):
                kind = "original"
            else:
                continue
            row = {"arxiv_id": identifier, "title": data.get("title") or path.stem, "doi": data.get("doi")}
            if all(isinstance(v, str) or v is None for v in row.values()):
                yield row, kind, path


def inventory(project: Project) -> Iterator[dict]:
    """Offline discovery reads only our receipts, never unrelated files under literature/."""
    for directory in sorted(project.papers.iterdir()):
        if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
            continue
        for kind in ("original", "pdf", "mineru"):
            receipt = safe(safe(directory / kind) / "provenance.json")
            if receipt.is_file():
                data = read_json(receipt)
                if data.get("format") == "vestigare-paper-v1":
                    row = {
                        k: data.get(k)
                        for k in (
                            "doi",
                            "title",
                            "authors",
                            "year",
                            "bibcode",
                            "arxiv_id",
                            "pmcid",
                            "is_retracted",
                            "verified",
                            "channel",
                        )
                    }
                    provider = (data.get("channel") or "").removesuffix("-pdf")
                    if provider in ("zenodo", "osti", *SHADOW):
                        key = data.get("archive_key")
                        url = data.get("source_url")
                        if (
                            not isinstance(key, str)
                            or not isinstance(url, str)
                            or folder(project, provider, key) != directory
                        ):
                            continue
                        row.update(archive_provider=provider, archive_key=key, archive_url=url)
                        if not row.get("doi"):
                            row["provider_id"] = provider + ":" + key
                    yield row
                    break


def verify(directory: Path) -> dict:
    record = read_json(safe(safe(directory) / "provenance.json"))
    if record.get("format") != "vestigare-paper-v1" or not record.get("checksums"):
        raise ValueError("Unrecognized archive receipt")
    for name, sha in record["checksums"].items():
        path = directory
        for part in relative(name).parts:
            path = safe(path / part)
        if not path.is_file() or digest(path.read_bytes()) != sha:
            raise ValueError("Archive checksum mismatch")
    return record


def publish(
    directory: Path,
    paper: dict,
    channel: str,
    url: str,
    bound: int,
    produce: Callable[[Path], None],
    **extra: object,
) -> dict:
    """Publish a complete artifact directory at once, so interrupted runs can reuse it."""
    safe(directory.parent).mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=directory.parent) as staging:
        root = Path(staging)
        produce(root)
        hashes, sources, images, blocks = {}, [], [], []
        size = 0
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            name = f.relative_to(root).as_posix()
            raw = f.read_bytes()
            size += len(raw)
            if size > bound:
                raise ValueError("Storage limit reached")
            hashes[name] = digest(raw)
            if f.suffix.lower() in {".tex", ".ltx"} and f.parent != root:
                sources.append(name)
                blocks.extend(coordinates(raw.decode("utf-8", "replace"), name))
            if f.suffix.lower() in IMAGES and name != "paper.pdf":
                images.append(name)
        data = dict(
            format="vestigare-paper-v1",
            channel=channel,
            source_url=url,
            recorded_at=_timestamp(),
            checksums=hashes,
            size=size,
            source_files=sources,
            images=images,
            blocks=blocks,
            pdf="paper.pdf" if "paper.pdf" in hashes else None,
            **metadata(paper),
            **extra,
        )
        if channel.startswith("arxiv-"):
            data["arxiv_id"] = extract_arxiv_id(url)
        write_json(root / "provenance.json", data)
        size += (root / "provenance.json").stat().st_size
        if size > bound:
            raise ValueError("Storage limit reached")
        if safe(directory).exists():
            raise FileExistsError("Archive destination already exists")
        root.replace(directory)
    return data


def describe(directory: Path, data: dict) -> dict:
    files = list(data["checksums"])
    return dict(
        directory=str(directory),
        channel=data["channel"],
        source_url=data["source_url"],
        receipt=str(directory / "provenance.json"),
        files=files,
        imported_from=data.get("imported_from"),
        tex=[f for f in data["source_files"] if f in files],
        images=[f for f in data["images"] if f in files],
        blocks={k: sum(b["kind"] == k for b in data["blocks"]) for k in ("equation", "table", "figure")},
    )


def text_source(artifact: dict, bound: int) -> tuple[str, str] | None:
    root = Path(artifact["directory"])
    paths = artifact["tex"] or ["paper.txt"]
    fragments = []
    for name in paths:
        if name not in artifact["files"]:
            continue
        path = root / relative(name)
        if path.stat().st_size > bound:
            return None
        raw = path.read_bytes()
        bound -= len(raw)
        fragments.append(raw.decode("utf8", "replace"))
    text = "\n".join(fragments)
    if text.strip():
        return (str(root / paths[0]) if len(paths) == 1 else str(root / "provenance.json")), text
    return None
