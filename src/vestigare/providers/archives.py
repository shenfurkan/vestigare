"""Separate archive title leads from DOI-bound full-text retrieval."""

from __future__ import annotations

from collections.abc import Callable
import re
from urllib.parse import quote, urljoin, urlsplit

from bs4 import BeautifulSoup

from vestigare.documents.metadata import extract_pdf_metadata
from vestigare.identifiers.doi import DOI_PATTERN
from vestigare.providers.annas_archive import DEFAULT_ANNA_MIRROR

SHADOW = ("scihub", "annas_archive")
HOSTS = {"scihub": "sci-hub.se", "annas_archive": DEFAULT_ANNA_MIRROR}


def landing(provider: str, doi: str) -> str:
    if not DOI_PATTERN.fullmatch(doi) or any(part in (".", "..") for part in doi.split("/")):
        raise ValueError("Invalid DOI for archive lookup")
    prefix = "scidb/" if provider == "annas_archive" else ""
    return f"https://{HOSTS[provider]}/{prefix}{quote(doi, safe='/')}"


def page(raw: bytes) -> BeautifulSoup:
    soup = BeautifulSoup(raw, "lxml")
    if soup.select_one("#captcha, .cf-turnstile, #challenge-form") or any(
        s in str(soup.title).lower() for s in ("just a moment", "access denied", "ddos-guard", "captcha")
    ):
        raise ValueError("Archive requires interactive access")
    return soup


def search(request: Callable, query: str, number: int, limit: int, timeout: float) -> list[dict]:
    """Return title leads only. A file hash or a search term does not establish a DOI."""
    root = "https://" + DEFAULT_ANNA_MIRROR
    raw = request(root + "/search", {"q": query, "page": number}, timeout, raw=True, bound=3_000_000)
    soup = page(raw)
    rows = {}
    for anchor in soup.select("a[href^='/md5/']"):
        match = re.fullmatch(r"/md5/([a-fA-F0-9]{32})/?(?:\?.*)?", anchor["href"])
        if not match:
            continue
        key = match[1].lower()
        heading = anchor.select_one("h2, h3, .js-aarecord-title")
        title = (heading or anchor).get_text(" ", strip=True)
        if title and (heading or key not in rows):
            rows[key] = dict(
                provider_id=key,
                title=title[:600],
                url=root + "/md5/" + key,
                publication_type="archive listing",
            )
    if not rows and not soup.select_one("form[action*='search'], .js-aarecord-list, input[name='q']"):
        raise ValueError("Unrecognized archive search page")
    return list(rows.values())[:limit]


def pdf(provider: str, doi: str, download: Callable[[str], bytes]) -> bytes:
    """Charge each transfer separately. Never follow arbitrary URLs from a landing page."""
    url = landing(provider, doi)
    raw = download(url)
    if raw.lstrip().startswith(b"%PDF-"):
        return raw
    soup = page(raw)
    for node in soup.select("embed[src], iframe[src], a[href]"):
        target = urljoin(url, node.get("src") or node.get("href"))
        parts = urlsplit(target)
        if (
            parts.scheme == "https"
            and parts.netloc == HOSTS[provider]
            and parts.path.lower().endswith(".pdf")
            and "\\" not in target
        ):
            return download(target.split("#", 1)[0])
    raise ValueError("Archive supplied no same-host PDF")


def check_doi(raw: bytes, doi: str) -> str:
    """Require an independent DOI signal from the PDF, never from the landing page."""
    declared = extract_pdf_metadata(raw).get("pdf_doi")
    if declared:
        if declared.casefold() != doi.casefold():
            raise ValueError("PDF metadata DOI mismatch")
        return "pdf-metadata-match"
    from io import BytesIO
    from pdfminer.high_level import extract_text

    first_page = extract_text(BytesIO(raw), maxpages=1)[:4000]
    found = {m[0].lower() for m in DOI_PATTERN.finditer(first_page)}
    if found != {doi.lower()}:
        raise ValueError("Missing or ambiguous first-page DOI")
    return "pdf-first-page-match"
